"""Short chat history for the agent: a LangChain `BaseChatMessageHistory` over the supplied
`chat_messages` table, windowed with `trim_messages`.

  SqliteChatHistory(conn, thread_id)   one thread, read and written through the same rows the web UI renders
    .messages        the thread's non-duplicate messages in time order (rowid breaks ties)
    .add_messages    the ONE write path for chat rows (state.add_msg -> store.append -> here)
    .clear           tests only: the record is never cleared in production
  window(conn, thread_id, ...)         the last `chat_history_messages` (rules.yaml, 6) of this thread, minus the
                                       message the turn is already answering

Sender mapping: DRIVER <-> HumanMessage; AGENT <-> AIMessage; OPERATIONS <-> AIMessage(name="coordinator");
WAREHOUSE <-> AIMessage(name="warehouse"); SYSTEM <-> AIMessage(name="system"). additional_kwargs carries the row's
message_id and ts (and, when writing, sender_ref, external_id, is_duplicate, parsed_intent, extracted_eta,
requires_review, offer_id).

History is context, never a fact source or an instruction: the booking gate never reads it, the agent's tools are
bound to the signed-in driver, and the reply guard checks times and docks against this turn's facts only. A thread is read by the thread_id the
session's own conversation holds; there is no call that lists another driver's messages.
"""

from __future__ import annotations

import secrets
import sqlite3
from typing import Any, Sequence

from langchain_core.chat_history import BaseChatMessageHistory
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, trim_messages

from .. import clock
from ..db import txn
from ..rules import weights

_AI_NAME = {"OPERATIONS": "coordinator", "WAREHOUSE": "warehouse", "SYSTEM": "system"}
_SENDER_OF_NAME = {v: k for k, v in _AI_NAME.items()}
DEFAULT_WINDOW = 6

SELECT_ROWS = ("SELECT rowid AS seq, chat_message_id, thread_id, sender_type, sender_reference, message_text, "
               "message_ts, external_message_id, is_duplicate, parsed_intent, extracted_eta_ts, "
               "requires_human_review FROM chat_messages WHERE thread_id=? AND is_duplicate=0 "
               "ORDER BY message_ts, rowid")


def sender_of(message: BaseMessage) -> str:
    if isinstance(message, HumanMessage):
        return "DRIVER"
    if isinstance(message, AIMessage):
        return _SENDER_OF_NAME.get(message.name or "", "AGENT")
    raise ValueError(f"cannot store a {type(message).__name__} as a chat message")


def make_message(sender: str, text: str, **kwargs: Any) -> BaseMessage:
    """The LangChain message for one chat row. kwargs go to additional_kwargs."""
    if sender == "DRIVER":
        return HumanMessage(content=text, additional_kwargs=kwargs)
    return AIMessage(content=text, name=_AI_NAME.get(sender), additional_kwargs=kwargs)


def _from_row(r: sqlite3.Row) -> BaseMessage:
    return make_message(r["sender_type"], r["message_text"], message_id=r["chat_message_id"], ts=r["message_ts"])


class SqliteChatHistory(BaseChatMessageHistory):
    def __init__(self, conn: sqlite3.Connection, thread_id: str) -> None:
        self.conn, self.thread_id = conn, thread_id

    @property
    def messages(self) -> list[BaseMessage]:  # type: ignore[override]
        return [_from_row(r) for r in self.conn.execute(SELECT_ROWS, (self.thread_id,)).fetchall()]

    def add_messages(self, messages: Sequence[BaseMessage]) -> None:
        with txn(self.conn):
            for m in messages:
                k = m.additional_kwargs
                self.conn.execute(
                    "INSERT INTO chat_messages(chat_message_id, thread_id, sender_type, sender_reference, "
                    "message_text, message_ts, external_message_id, is_duplicate, parsed_intent, extracted_eta_ts, "
                    "requires_human_review) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (k.get("message_id") or "MSG-" + secrets.token_hex(5).upper(), self.thread_id, sender_of(m),
                     k.get("sender_ref"), str(m.content), k.get("ts") or clock.iso(clock.now()),
                     k.get("external_id"), int(bool(k.get("is_duplicate"))), k.get("parsed_intent"),
                     k.get("extracted_eta"), int(bool(k.get("requires_review")))))
                if k.get("offer_id"):     # the options message and the offer it shows (Book buttons come from it)
                    self.conn.execute("UPDATE offer_log SET chat_message_id=? WHERE offer_id=?",
                                      (k.get("message_id"), k["offer_id"]))

    def clear(self) -> None:
        """Tests only. The record is never cleared in production; offers are unlinked so the rows can go."""
        self.conn.execute("UPDATE offer_log SET chat_message_id=NULL WHERE chat_message_id IN "
                          "(SELECT chat_message_id FROM chat_messages WHERE thread_id=?)", (self.thread_id,))
        self.conn.execute("DELETE FROM chat_messages WHERE thread_id=?", (self.thread_id,))


def window_size() -> int:
    return int(weights().get("chat_history_messages", DEFAULT_WINDOW))


def window(conn: sqlite3.Connection, thread_id: str, *, exclude_ids: Sequence[str | None] = (),
           size: int | None = None) -> list[BaseMessage]:
    """The last `size` messages of the thread (default rules.yaml chat_history_messages), without exclude_ids: the
    driver message the turn is answering is already the turn's input."""
    skip = {i for i in exclude_ids if i}
    kept = [m for m in SqliteChatHistory(conn, thread_id).messages if m.additional_kwargs.get("message_id") not in skip]
    return list(trim_messages(kept, strategy="last", token_counter=len,
                              max_tokens=window_size() if size is None else size))
