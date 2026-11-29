"""The ConversationStore seam: where a driver's conversation state, its messages and the pending booking confirmation live.

SQLite is the only system of record. Everything the driver chat persists goes through this protocol:

  chat_threads        supplied header row per thread (thread_status kept in step with the stage)
  chat_messages       supplied table; every driver message, agent reply, coordinator reply and engine notice is one
                      row, written live in the same transaction as the booking / swap / notice it belongs to
  conversation_state  one row per thread, three owners, three columns:
                        data_json     the driver turn (`save`): stage, shipment, facts, offer, pending question ...
                        sweep_json    the 15 s ticker (`set_sweep_fields`): nudged_offer_id, nudged_at, stalled_card
                        pending_json  the armed booking confirmation (arm / take / clear)
  offer_log           options shown to the driver; offer_log.chat_message_id links the options message to its offer,
                      and the web payload (options, offer_id, as_of_hhmm) is rebuilt from it

Disjoint columns and single statements mean a driver turn that waits seconds on a model cannot erase what the sweep
recorded meanwhile, with no lock held across a model call. The confirmation is consumed by one UPDATE inside its own
BEGIN IMMEDIATE: of any number of concurrent callers exactly one sees rowcount 1.

Message kind (the web contract) is derived, not stored: parsed_intent OFFER_OPTIONS -> options, ASK_SHIPMENT ->
pick_load, a hand-off situation -> handoff, anything else -> text. Chat rows are written through
history.SqliteChatHistory.add_messages (one write path).
"""

from __future__ import annotations

import hmac
import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol

from .. import clock
from ..db import dumps, row, txn
from .history import SELECT_ROWS, SqliteChatHistory, make_message

SWEEP_KEYS = ("nudged_offer_id", "nudged_at", "stalled_card")
_STATUS = {"ESCALATED": "ESCALATED", "WITH_COORDINATOR": "ESCALATED", "CONFIRMED": "RESOLVED",
           "PENDING_APPROVAL": "WAITING_FOR_WAREHOUSE", "CLARIFY_DELAY": "WAITING_FOR_DRIVER",
           "CLARIFY_SHIPMENT": "WAITING_FOR_DRIVER", "OFFERED": "WAITING_FOR_DRIVER"}
HANDOFF_INTENTS = frozenset({"HANDOFF", "SAFETY", "ESCALATE", "ESCALATED_NO_SLOT", "AGENT_FAILURE"})
_KIND_INTENT = {"options": "OFFER_OPTIONS", "pick_load": "ASK_SHIPMENT"}
_UPDATABLE = {"parsed_intent": "parsed_intent", "extracted_eta": "extracted_eta_ts",
              "requires_review": "requires_human_review"}


@dataclass
class ConvState:
    thread_id: str
    driver_id: str
    stage: str
    shipment_id: str | None
    data: dict[str, Any]                                    # turn-owned: facts, pending, offer_id, offers, carry, ...
    sweep: dict[str, Any] = field(default_factory=dict)     # sweep-owned: nudged_offer_id, nudged_at, stalled_card
    opened_at: str = ""
    updated_at: str = ""


@dataclass
class ChatMessage:
    id: str
    thread_id: str
    sender: str                                             # DRIVER | AGENT | OPERATIONS | WAREHOUSE | SYSTEM
    text: str
    ts: str
    kind: str = "text"
    payload: dict[str, Any] = field(default_factory=dict)
    sender_ref: str | None = None
    external_id: str | None = None
    is_duplicate: bool = False
    parsed_intent: str | None = None
    extracted_eta: str | None = None
    requires_review: bool = False
    seq: int = -1                                           # rowid of the chat_messages row


class ConversationStore(Protocol):
    def create(self, s: ConvState) -> None: ...
    def load(self, thread_id: str) -> ConvState | None: ...
    def today_thread(self, driver_id: str, day: str) -> str | None: ...
    def save(self, s: ConvState) -> None: ...
    def set_sweep_fields(self, thread_id: str, fields: dict[str, Any]) -> None: ...
    def arm_confirmation(self, thread_id: str, pc: dict[str, Any]) -> None: ...
    def peek_confirmation(self, thread_id: str) -> dict[str, Any] | None: ...
    def take_confirmation(self, thread_id: str) -> dict[str, Any] | None: ...
    def take_confirmation_if(self, thread_id: str, token: str) -> tuple[dict[str, Any] | None, bool]: ...
    def clear_confirmation(self, thread_id: str) -> None: ...
    def append(self, m: ChatMessage) -> ChatMessage: ...
    def update_message(self, thread_id: str, msg_id: str, **fields: Any) -> None: ...
    def messages(self, thread_id: str) -> list[ChatMessage]: ...
    def find_duplicate(self, driver_id: str, text: str, now: datetime, window: timedelta) -> str | None: ...
    def offered_threads(self) -> list[str]: ...
    def latest_thread_for_shipment(self, driver_id: str, shipment_id: str) -> str | None: ...
    def transcript(self, thread_id: str) -> list[dict[str, Any]]: ...


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


def kind_of(sender: str, parsed_intent: str | None) -> str:
    if sender != "AGENT":
        return "text"
    if parsed_intent == "OFFER_OPTIONS":
        return "options"
    if parsed_intent == "ASK_SHIPMENT":
        return "pick_load"
    return "handoff" if (parsed_intent or "").upper() in HANDOFF_INTENTS else "text"


class SqliteConversationStore:
    """See the module docstring. `conn` is the caller's connection: its open transaction (if any) is the
    transaction every write here joins."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    # ---- conversation state

    def create(self, s: ConvState) -> None:
        s.updated_at = s.updated_at or s.opened_at
        with txn(self.conn):
            self.conn.execute("INSERT INTO chat_threads(thread_id, driver_id, shipment_id, opened_at, thread_status, "
                              "thread_intent) VALUES (?,?,?,?,?,?)",
                              (s.thread_id, s.driver_id, s.shipment_id, s.opened_at, "OPEN", "UNKNOWN"))
            self.conn.execute("INSERT INTO conversation_state(thread_id, driver_id, stage, shipment_id, data_json, "
                              "sweep_json, updated_at) VALUES (?,?,?,?,?,?,?)",
                              (s.thread_id, s.driver_id, s.stage, s.shipment_id, dumps(s.data), dumps(s.sweep),
                               s.updated_at))

    def load(self, thread_id: str) -> ConvState | None:
        r = row(self.conn, "SELECT c.driver_id, c.stage, c.shipment_id, c.data_json, c.sweep_json, c.updated_at, "
                           "t.opened_at FROM conversation_state c JOIN chat_threads t ON t.thread_id = c.thread_id "
                           "WHERE c.thread_id=?", (thread_id,))
        if r is None:
            return None
        return ConvState(thread_id, r["driver_id"], r["stage"], r["shipment_id"] or None, json.loads(r["data_json"]),
                         json.loads(r["sweep_json"] or "{}"), r["opened_at"], r["updated_at"])

    def today_thread(self, driver_id: str, day: str) -> str | None:
        r = row(self.conn, "SELECT c.thread_id FROM conversation_state c JOIN chat_threads t "
                           "ON t.thread_id = c.thread_id WHERE c.driver_id=? AND substr(t.opened_at,1,10)=? "
                           "ORDER BY t.opened_at DESC, c.rowid DESC LIMIT 1", (driver_id, day))
        return r["thread_id"] if r else None

    def save(self, s: ConvState) -> None:
        """The turn's columns only: never sweep_json and never pending_json."""
        s.updated_at = clock.iso(clock.now())
        with txn(self.conn):
            self.conn.execute("UPDATE conversation_state SET stage=?, shipment_id=?, data_json=?, updated_at=? "
                              "WHERE thread_id=?", (s.stage, s.shipment_id, dumps(s.data), s.updated_at, s.thread_id))
            if s.shipment_id:
                self.conn.execute("UPDATE chat_threads SET shipment_id=? WHERE thread_id=? AND shipment_id IS NULL",
                                  (s.shipment_id, s.thread_id))
            self.conn.execute("UPDATE chat_threads SET thread_status=? WHERE thread_id=?",
                              (_STATUS.get(s.stage, "OPEN"), s.thread_id))

    def set_sweep_fields(self, thread_id: str, fields: dict[str, Any]) -> None:
        """The sweep's columns only. Read-modify-write inside BEGIN IMMEDIATE (or the caller's open transaction)."""
        with txn(self.conn):
            r = row(self.conn, "SELECT sweep_json FROM conversation_state WHERE thread_id=?", (thread_id,))
            if r is None:
                return
            sweep = json.loads(r["sweep_json"] or "{}")
            for name, v in fields.items():
                if v is None:
                    sweep.pop(name, None)
                else:
                    sweep[name] = v
            self.conn.execute("UPDATE conversation_state SET sweep_json=? WHERE thread_id=?",
                              (dumps(sweep), thread_id))

    # ---- the pending booking confirmation

    def arm_confirmation(self, thread_id: str, pc: dict[str, Any]) -> None:
        with txn(self.conn):
            self.conn.execute("UPDATE conversation_state SET pending_json=? WHERE thread_id=?",
                              (dumps(pc), thread_id))

    def peek_confirmation(self, thread_id: str) -> dict[str, Any] | None:
        r = row(self.conn, "SELECT pending_json FROM conversation_state WHERE thread_id=?", (thread_id,))
        return json.loads(r["pending_json"]) if r and r["pending_json"] else None

    def _consume(self, thread_id: str, token: str) -> bool:
        """Clear the confirmation if it still holds this token. One statement in its own BEGIN IMMEDIATE: of any
        number of concurrent callers exactly one gets rowcount 1."""
        with txn(self.conn):
            cur = self.conn.execute("UPDATE conversation_state SET pending_json=NULL WHERE thread_id=? "
                                    "AND pending_json IS NOT NULL AND json_extract(pending_json,'$.token')=?",
                                    (thread_id, token))
            return cur.rowcount == 1

    def take_confirmation(self, thread_id: str) -> dict[str, Any] | None:
        """The typed-YES path: consumes whatever is armed, by the token it holds."""
        pc = self.peek_confirmation(thread_id)
        return pc if pc is not None and self._consume(thread_id, str(pc["token"])) else None

    def take_confirmation_if(self, thread_id: str, token: str) -> tuple[dict[str, Any] | None, bool]:
        """(confirmation, matched). Consumed only on a token match, and only by the one caller whose UPDATE
        changes the row. A wrong token leaves it in place."""
        pc = self.peek_confirmation(thread_id)
        if pc is None:
            return None, False
        if not token or not hmac.compare_digest(str(token), str(pc["token"])):
            return pc, False
        return (pc, True) if self._consume(thread_id, str(pc["token"])) else (None, False)

    def clear_confirmation(self, thread_id: str) -> None:
        self.conn.execute("UPDATE conversation_state SET pending_json=NULL WHERE thread_id=? "
                          "AND pending_json IS NOT NULL", (thread_id,))

    # ---- messages

    def append(self, m: ChatMessage) -> ChatMessage:
        intent = m.parsed_intent or (_KIND_INTENT.get(m.kind) if m.sender == "AGENT" else None)
        SqliteChatHistory(self.conn, m.thread_id).add_messages([make_message(
            m.sender, m.text, message_id=m.id, ts=m.ts, sender_ref=m.sender_ref, external_id=m.external_id,
            is_duplicate=m.is_duplicate, parsed_intent=intent, extracted_eta=m.extracted_eta,
            requires_review=m.requires_review, offer_id=m.payload.get("offer_id") if m.kind == "options" else None)])
        m.parsed_intent = intent
        m.seq = self.conn.execute("SELECT rowid FROM chat_messages WHERE chat_message_id=?", (m.id,)).fetchone()[0]
        return m

    def update_message(self, thread_id: str, msg_id: str, **fields: Any) -> None:
        unknown = set(fields) - set(_UPDATABLE)
        if unknown:
            raise ValueError(f"cannot update message fields {sorted(unknown)}")
        if not fields:
            return
        sets = ", ".join(f"{_UPDATABLE[k]}=?" for k in fields)
        vals = [int(bool(v)) if k == "requires_review" else v for k, v in fields.items()]
        self.conn.execute(f"UPDATE chat_messages SET {sets} WHERE chat_message_id=? AND thread_id=?",
                          (*vals, msg_id, thread_id))

    def _offer_payload(self, offer_id: str) -> dict[str, Any]:
        o = row(self.conn, "SELECT options_json, as_of FROM offer_log WHERE offer_id=?", (offer_id,))
        if o is None:
            return {}
        return {"options": json.loads(o["options_json"]), "offer_id": offer_id, "as_of_hhmm": clock.hhmm(o["as_of"])}

    def messages(self, thread_id: str) -> list[ChatMessage]:
        offers = {r["chat_message_id"]: r["offer_id"] for r in self.conn.execute(
            "SELECT o.chat_message_id, o.offer_id FROM offer_log o JOIN chat_messages m "
            "ON m.chat_message_id = o.chat_message_id WHERE m.thread_id=?", (thread_id,))}
        out = []
        for r in self.conn.execute(SELECT_ROWS, (thread_id,)).fetchall():
            kind = kind_of(r["sender_type"], r["parsed_intent"])
            payload = self._offer_payload(offers[r["chat_message_id"]]) if r["chat_message_id"] in offers else {}
            out.append(ChatMessage(r["chat_message_id"], r["thread_id"], r["sender_type"], r["message_text"],
                                   r["message_ts"], "options" if payload else kind, payload, r["sender_reference"],
                                   r["external_message_id"], bool(r["is_duplicate"]), r["parsed_intent"],
                                   r["extracted_eta_ts"], bool(r["requires_human_review"]), r["seq"]))
        return out

    def find_duplicate(self, driver_id: str, text: str, now: datetime, window: timedelta) -> str | None:
        """Same normalised text from this driver in any thread within [now - window, now], newest first. A text of
        up to 3 words is not a duplicate when an agent message followed it: "no", "yes", "1" answer whatever was
        just asked."""
        norm = _norm(text)
        short = len(norm.split()) <= 3
        lo = now - window
        for r in self.conn.execute(
                "SELECT m.rowid AS seq, m.chat_message_id, m.thread_id, m.message_text, m.message_ts "
                "FROM chat_messages m JOIN chat_threads t ON t.thread_id = m.thread_id "
                "WHERE t.driver_id=? AND m.sender_type='DRIVER' AND m.is_duplicate=0 AND m.message_ts>=? "
                "ORDER BY m.message_ts DESC, m.rowid DESC", (driver_id, clock.iso(lo - timedelta(days=1)))):
            at = clock.parse(r["message_ts"])
            if not lo <= at <= now or _norm(r["message_text"]) != norm:
                continue
            if short and self.conn.execute("SELECT 1 FROM chat_messages WHERE thread_id=? AND sender_type='AGENT' "
                                           "AND rowid>?", (r["thread_id"], r["seq"])).fetchone():
                return None
            return r["chat_message_id"]
        return None

    # ---- lookups

    def offered_threads(self) -> list[str]:
        return [r["thread_id"] for r in self.conn.execute(
            "SELECT thread_id FROM conversation_state WHERE stage='OFFERED' ORDER BY thread_id")]

    def latest_thread_for_shipment(self, driver_id: str, shipment_id: str) -> str | None:
        r = row(self.conn, "SELECT thread_id FROM conversation_state WHERE driver_id=? AND shipment_id=? "
                           "ORDER BY updated_at DESC, rowid DESC LIMIT 1", (driver_id, shipment_id))
        return r["thread_id"] if r else None

    def transcript(self, thread_id: str) -> list[dict[str, Any]]:
        return [{"from": m.sender.lower(), "ts": m.ts, "text": m.text} for m in self.messages(thread_id)]


def store(conn: sqlite3.Connection) -> ConversationStore:
    return SqliteConversationStore(conn)
