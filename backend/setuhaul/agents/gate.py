"""The booking gate: the only way a driver chat books, and no LLM can reach it.

    Book button   handle_action({"type":"book", offer_id, slot_id})          -> commit_booking
    Typed "yes"   1. the agent's read_message reads "book option 2": code ARMS a confirmation (nothing booked)
                     pending confirmation = {token, offer_id, slot_id, expires_at = now + 5 min}, kept by the
                     ConversationStore and consumed atomically (take_confirmation) before any commit
                  2. next driver turn, BEFORE any model is called: check_typed()
                     armed + unexpired + same offer still current + text in the fixed affirmative list -> commit
                     anything else -> the confirmation is cleared and the turn goes to the agents
    Confirm tap   handle_action({"type":"confirm_booking", token}) -> check_token() -> commit_booking

commit_booking re-validates that the offer belongs to this driver's conversation and load, is the latest offer and
contains the slot, then calls engine.book_slot, which re-checks every hard rule inside BEGIN IMMEDIATE. The model's
opinion (including an AFFIRM intent) is never consulted for a commit. tools.py does not import this module.
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .. import clock, engine
from ..chat.store import ConversationStore
from ..db import row

CONFIRM_TTL = timedelta(minutes=5)

# Whole-message affirmatives. A message counts only if it is one of these phrases, or made only of AFFIRM_WORDS and
# FILLER_WORDS with at least one affirm word ("yes please", "haan ji", "ok book it"). "yes but D2" does not count.
AFFIRM_PHRASES = frozenset({
    "yes", "y", "yeah", "yep", "yup", "ok", "okay", "k", "confirm", "confirmed", "book it", "book", "go ahead",
    "haan", "han", "ha", "haa", "haan ji", "ji", "ji haan", "theek hai", "thik hai", "theek", "sahi", "sahi hai",
    "kar do", "book kar do", "हाँ", "हां", "हा", "जी", "जी हाँ", "हाँ जी", "ठीक है", "बुक कर दो",
})
AFFIRM_WORDS = frozenset({"yes", "y", "yeah", "yep", "yup", "ok", "okay", "confirm", "haan", "han", "ha", "haa", "ji",
                          "theek", "thik", "sahi", "हाँ", "हां", "हा", "जी", "ठीक"})
FILLER_WORDS = frozenset({"please", "pls", "plz", "book", "it", "do", "kar", "karo", "kardo", "hai", "bhai", "sir",
                          "that", "one", "go", "ahead", "है", "कर", "दो", "करो", "बुक"})


def _norm(text: str) -> str:
    t = unicodedata.normalize("NFC", (text or "").strip().lower())
    t = re.sub(r"[.!,?।‍‌'\"]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def is_affirmative(text: str) -> bool:
    t = _norm(text)
    if not t or len(t) > 40:
        return False
    if t in AFFIRM_PHRASES:
        return True
    words = t.split(" ")
    return any(w in AFFIRM_WORDS for w in words) and all(w in AFFIRM_WORDS or w in FILLER_WORDS for w in words)


def arm(st: ConversationStore, thread_id: str, *, offer_id: str, option: dict[str, Any],
        now: datetime) -> dict[str, Any]:
    """Store a pending confirmation for one option of the current offer. Books nothing."""
    pc = {"token": secrets.token_urlsafe(12), "offer_id": offer_id, "slot_id": option["slot_id"],
          "dock_code": option["dock_code"], "start_hhmm": option["start_hhmm"], "end_hhmm": option["end_hhmm"],
          "armed_at": clock.iso(now), "expires_at": clock.iso(now + CONFIRM_TTL)}
    st.arm_confirmation(thread_id, pc)
    return pc


@dataclass
class GateResult:
    kind: str                       # none | commit | expired | stale | cleared | mismatch
    confirmation: dict[str, Any] | None = None


def _live(pc: dict[str, Any], stage: str, current_offer_id: str | None, now: datetime) -> str | None:
    if now > clock.parse(pc["expires_at"]):
        return "expired"
    if stage != "OFFERED" or pc.get("offer_id") != current_offer_id:
        return "stale"
    return None


def check_typed(st: ConversationStore, thread_id: str, *, stage: str, current_offer_id: str | None, text: str,
                now: datetime) -> GateResult:
    """Runs on every driver text turn before any model. Takes (consumes) the pending confirmation either way."""
    pc = st.take_confirmation(thread_id)
    if not pc:
        return GateResult("none")
    bad = _live(pc, stage, current_offer_id, now)
    if bad:
        return GateResult(bad, pc)
    return GateResult("commit", pc) if is_affirmative(text) else GateResult("cleared", pc)


def check_token(st: ConversationStore, thread_id: str, *, stage: str, current_offer_id: str | None,
                token: str | None, now: datetime) -> GateResult:
    """The Confirm tap. A wrong token leaves the real confirmation in place; a good or expired one consumes it."""
    pc, matched = st.take_confirmation_if(thread_id, token or "")
    if pc is None:
        return GateResult("none")
    if not matched:
        return GateResult("mismatch", pc)
    bad = _live(pc, stage, current_offer_id, now)
    return GateResult(bad, pc) if bad else GateResult("commit", pc)


def public(st: ConversationStore, thread_id: str, *, stage: str, current_offer_id: str | None,
           now: datetime) -> dict[str, Any] | None:
    """The pending confirmation as the web UI sees it (TurnResult.pending_confirmation)."""
    pc = st.peek_confirmation(thread_id)
    if not pc or _live(pc, stage, current_offer_id, now):
        return None
    return {"token": pc["token"], "dock_code": pc["dock_code"], "start_hhmm": pc["start_hhmm"],
            "end_hhmm": pc["end_hhmm"], "expires_hhmm": clock.hhmm(pc["expires_at"])}


def commit_booking(conn: sqlite3.Connection, *, driver_id: str, thread_id: str, stage: str, current_offer_id: str | None,
                   shipment_id: str | None, offer_id: str | None, slot_id: str | None,
                   idem_key: str | None) -> dict[str, Any]:
    """Book an option of this conversation's current offer, triggered by the driver (Book tap or confirmed YES).
    Returns engine.book_slot's result plus the offer's constraints, or {"status": "REFUSED", "why": ...}."""
    offer = row(conn, "SELECT * FROM offer_log WHERE offer_id=?", (offer_id,)) if offer_id else None
    why = None
    if offer is None:
        why = "unknown offer"
    elif offer["thread_id"] != thread_id:
        why = "offer belongs to another conversation"
    elif stage != "OFFERED" or offer_id != current_offer_id:
        why = "not the latest offer"
    elif shipment_id is None or offer["shipment_id"] != shipment_id:
        why = "offer is for another load"
    elif not any(o["slot_id"] == slot_id for o in json.loads(offer["options_json"])):
        why = "slot is not in the offer"
    else:
        owner = row(conn, "SELECT driver_id FROM shipments WHERE shipment_id=?", (shipment_id,))
        if owner is None or owner["driver_id"] != driver_id:
            why = "load is not on this driver's account"
    if why:
        return {"status": "REFUSED", "why": why}
    assert offer is not None and slot_id is not None and shipment_id is not None
    cons = engine.Constraints.from_json(json.loads(offer["constraints_json"]))
    res = engine.book_slot(conn, shipment_id=shipment_id, slot_id=slot_id, cons=cons, idem_key=idem_key,
                           actor_driver_id=driver_id, source="DRIVER_CHAT")
    return {**res, "cons": cons}
