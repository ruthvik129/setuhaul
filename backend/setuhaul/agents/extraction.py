"""TurnExtraction: what one driver message says, and the code checks applied to it.

The agent fills this record as the arguments of its forced first tool call, `read_message` (assistant.py). There is
no separate model call for it any more.

Guardrails (code, after the model):
  - pydantic: intent from a fixed list, times HH:MM in 00:00-23:59, minutes 0-1440. Invalid -> the agent gets the error
    and one retry, then AgentUnavailable (the orchestrator hands off; nothing is booked).
  - validate(): an arrival or finish time more than 1 h in the past is dropped (implausible); an option index outside
    the offer on screen is dropped; a shipment reference that is not one of the driver's own loads is dropped. Every
    drop is returned so the trace records it.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator

from .. import clock

Intent = Literal["REPORT_DELAY", "ASK_OPTIONS", "BOOK", "CHECK_STATUS", "CANCEL", "ON_TIME", "SELECT_SHIPMENT",
                 "AFFIRM", "DENY", "WANTS_HUMAN", "SAFETY", "OTHER"]


def _hhmm(v: Optional[str]) -> Optional[str]:
    if v is None or str(v).strip() == "":
        return None
    v = str(v).strip()
    parts = v.split(":")
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit() or len(parts[1]) != 2:
        raise ValueError(f"time must be HH:MM, got {v!r}")
    h, m = int(parts[0]), int(parts[1])
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError(f"time out of range: {v!r}")
    return f"{h:02d}:{m:02d}"


class TurnExtraction(BaseModel):
    """What one driver message says. Times are 24 h "HH:MM" on the demo day; None = not stated."""

    intent: Intent = "OTHER"
    delay_reason: Optional[Literal["TRAFFIC", "BREAKDOWN", "WEATHER", "LATE_DEPARTURE", "LOADING_DELAY",
                                   "ROUTE_ISSUE", "OTHER"]] = None
    arrival_time: Optional[str] = Field(None, description="arrival at the warehouse, 24h HH:MM")
    arrives_in_minutes: Optional[int] = Field(None, description="'reaching in 2 hours' -> 120 (minutes from now)")
    delay_minutes: Optional[int] = Field(None, description="'late by one hour' -> 60")
    delay_is_repair_time: Optional[bool] = Field(None, description="the minutes describe a repair")
    approximate: bool = Field(False, description="around / about / lagbhag / maybe")
    latest_finish_time: Optional[str] = Field(None, description="unloading must be finished by, 24h HH:MM")
    no_finish_constraint: bool = Field(False, description="the driver has no time limit")
    chosen_option_index: Optional[int] = Field(None, description="1-based option on screen")
    chosen_dock: Optional[str] = None
    chosen_time: Optional[str] = None
    shipment_reference: Optional[str] = Field(None, description="SHP#### or ORD-######-### written in the message")
    shipment_index: Optional[int] = Field(None, description="'first'/'second' load when asked which load")
    safety_concern: Optional[str] = None
    regulated_cargo_mentioned: bool = Field(False, description="the driver says the cargo is hazardous or regulated")
    penalty_or_commitment_mentioned: bool = Field(
        False, description="asks about a penalty, detention or late fee, compensation, a deduction, or a promise to "
                           "the customer")
    claims_on_site: Optional[Literal["AT_GATE", "AT_DOCK", "UNLOADING"]] = Field(
        None, description="the driver says they are at the warehouse gate, at a dock, or unloading NOW")
    repair_or_total: Optional[Literal["REPAIR", "TOTAL"]] = None
    language: Literal["en", "hi", "mixed"] = "en"

    @field_validator("arrival_time", "latest_finish_time", "chosen_time")
    @classmethod
    def _times(cls, v: Optional[str]) -> Optional[str]:
        return _hhmm(v)

    @field_validator("delay_minutes", "arrives_in_minutes")
    @classmethod
    def _minutes(cls, v: Optional[int]) -> Optional[int]:
        if v is not None and not 0 <= v <= 24 * 60:
            raise ValueError("minutes out of range 0-1440")
        return v

    @field_validator("chosen_dock")
    @classmethod
    def _dock(cls, v: Optional[str]) -> Optional[str]:
        return v.strip().upper().replace(" ", "") if v else None


def validate(x: TurnExtraction, *, now: datetime, offer_size: int,
             own_refs: dict[str, str]) -> tuple[TurnExtraction, list[dict[str, Any]]]:
    """Semantic checks the schema cannot do. own_refs maps every own SHP id / order reference (upper case) to the
    shipment id. Returns the cleaned extraction and the list of dropped fields."""
    d = x.model_dump()
    dropped: list[dict[str, Any]] = []
    for f in ("arrival_time", "latest_finish_time"):
        if d[f] and clock.at_time(now, *map(int, d[f].split(":"))) < now - timedelta(hours=1):
            dropped.append({"field": f, "value": d[f], "why": "more than 1 h in the past"})
            d[f] = None
    if d["chosen_option_index"] is not None and not 1 <= d["chosen_option_index"] <= offer_size:
        dropped.append({"field": "chosen_option_index", "value": d["chosen_option_index"],
                        "why": f"not an option on screen (1-{offer_size})"})
        d["chosen_option_index"] = None
    ref = (d["shipment_reference"] or "").strip().upper().replace(" ", "")
    if ref:
        if ref in own_refs:
            d["shipment_reference"] = own_refs[ref]
        else:
            dropped.append({"field": "shipment_reference", "value": d["shipment_reference"],
                            "why": "not one of this driver's loads"})
            d["shipment_reference"] = None
    return TurnExtraction(**d), dropped
