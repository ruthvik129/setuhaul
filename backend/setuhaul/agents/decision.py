"""Validation of the agent's decision. Pure: no database access, no model, no side effect.

The agent's decision is authoritative: the orchestrator does what it says. This module is the only place that
checks it, against what the tools actually returned in this turn (ToolSession) and what code knows about the
conversation (DecisionView). The agent gets one retry with the reason; a second rejection hands the case off.
A hard safety net (SAFETY, wants a human, cancel, a search with no options) overrides the decision, so those turns
are never rejected into a retry.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .assistant import TurnReport
from .tools import ToolSession


@dataclass(frozen=True)
class DecisionView:
    """What code knows after the agent's tool calls (built by chat.understand.decision_view)."""

    focus: str | None                 # the conversation's load after tool-driven selection
    own_ids: frozenset[str]           # every own load id, closed ones included
    active_ids: tuple[str, ...]
    owned: bool                       # stage WITH_COORDINATOR / ESCALATED
    no_shipment: bool                 # stage NO_SHIPMENT or no active load
    stage: str
    open_question: str | None         # conv.pending in {"confirm_eta", "repair_or_total"}: code asked, unanswered
    driver_eta_known: bool            # the conversation holds an ETA for the focus load
    latest_finish_known: bool         # the driver answered ("none" counts) or the DB holds one
    asked_finish: bool
    nets_due: bool                    # a hard safety net fires anyway
    regulated: bool = False           # regulated cargo (D12): never offered or kept, always a coordinator


@dataclass
class Verdict:
    ok: bool
    reason: str | None = None
    target: str | None = None         # the load the decision is about
    search: dict[str, Any] | None = None   # OFFER evidence: the last search for target
    fit: dict[str, Any] | None = None      # KEEP evidence: the last fitting check for target


def last_search(session: ToolSession, sid: str | None) -> dict[str, Any] | None:
    return next((s for s in reversed(session.searches) if s["shipment_id"] == sid), None)


def _normalise(session: ToolSession, ref: str | None) -> str | None:
    ref = (ref or "").strip().upper()
    return next((sid for sid, v in session.own.items() if ref in (sid, v["order_reference"].upper())), None) \
        if ref else None


def validate(report: TurnReport, view: DecisionView, session: ToolSession) -> Verdict:
    d = report.decision
    target = view.focus
    if report.shipment_id:
        target = _normalise(session, report.shipment_id)
        if target is None or target not in view.own_ids:                         # 1 input
            return Verdict(False, f"{report.shipment_id} is not one of the driver's loads")
    searches = [s for s in session.searches if s["shipment_id"] == target]
    with_options = [s for s in searches if s["search"]["options"]]
    fits = [c for c in session.checks if c["shipment_id"] == target and c.get("fits")]
    search, fit = (with_options or searches or [None])[-1], (fits or [None])[-1]
    ok = Verdict(True, target=target, search=search, fit=fit)

    if view.nets_due:                                                           # 0 nets win
        return ok
    if session.escalation is not None and d != "ESCALATED":                     # 2 escalation is final
        return Verdict(False, "an escalation was already opened this turn, so the decision must be ESCALATED")
    if d == "ESCALATED":
        if session.escalation is None:
            return Verdict(False, "ESCALATED requires the escalate tool")
        return ok                    # the case is already with the coordinator: nothing else can apply
    if view.open_question and not (d == "ASK_DRIVER" and report.ask == view.open_question):    # 3 open question
        return Verdict(False, f"a {view.open_question} question is open and unanswered; ask it with "
                              f"ASK_DRIVER ask={view.open_question}")
    if view.focus is None and len(view.active_ids) >= 2 and not view.owned \
            and not (d == "ASK_DRIVER" and report.ask == "shipment"):           # 4 which load
        return Verdict(False, "the driver has several loads and none is chosen; ask which one "
                              "(ASK_DRIVER ask=shipment)")

    if view.regulated and d in ("OFFER_OPTIONS", "KEEP_CURRENT"):               # 4b regulated load
        return Verdict(False, "this is a regulated load: escalate(REGULATED_LOAD), never offer options or keep a slot")

    if d == "OFFER_OPTIONS":                                                    # 5
        if view.owned or not any(s["offer_id"] for s in with_options):
            return Verdict(False, f"OFFER requires a search with options for {target} in this turn")
    elif d == "KEEP_CURRENT":                                                   # 6
        if view.owned or not fits:
            return Verdict(False, "the current slot does not fit")
    elif d == "ASK_DRIVER":                                                     # 7
        why = _ask_problem(report.ask, view)
        if why:
            return Verdict(False, why)
    elif d == "ANSWER_STATUS":                                                  # 8
        if not view.no_shipment and target not in session.status_reads:
            return Verdict(False, "call get_booking_status first")

    if d in ("NO_ACTION", "ANSWER_STATUS") and with_options \
            or d == "NO_ACTION" and fits:                                       # 9 evidence ignored
        return Verdict(False, "your tools found options/fit; decide OFFER/ASK/KEEP")
    return ok


def _ask_problem(ask: str | None, v: DecisionView) -> str | None:
    if v.owned or v.no_shipment:
        return "there is nothing to ask: the coordinator has the case or the driver has no active load"
    if ask == "shipment" and (v.focus is not None or len(v.active_ids) < 2):
        return "the load is already known; do not ask which load"
    if ask == "arrival" and v.driver_eta_known:
        return "the driver's arrival time is already known"
    if ask in ("confirm_eta", "repair_or_total") and v.open_question != ask:
        return f"no {ask} question is open"
    if ask == "latest_finish" and (v.latest_finish_known or v.asked_finish or not v.driver_eta_known):
        return "the latest finish is already known or was already asked, or the arrival is not known yet"
    if ask == "option_choice" and v.stage != "OFFERED":
        return "there are no options on screen to choose from"
    return None
