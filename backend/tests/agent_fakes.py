"""A LangChain fake chat model for the one driver-chat agent, plus a scripted driver session. No network.

The model replays a script of AIMessages: one per model call (round). Round 1 is the forced `read_message` call (the
TurnExtraction fields), later rounds call tools, the last round calls `finish_turn` (decision + reply). Helpers build
the messages: read(...), call(...), calls(...) (several tool calls in ONE round), finish(...), check / search /
escalate / status. Without a scripted `reply` the agent writes none, so the code-written draft goes out and evals
assert the exact wording the system guarantees; guard tests script a reply on purpose (reply_with= or reply=).
"""

from __future__ import annotations

import itertools
import json
import sqlite3
import time
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

from setuhaul import agent, engine
from setuhaul.agents import AgentSet, make_agents
from setuhaul.chat.store import ChatMessage, store as chat_store
from setuhaul.db import row
from setuhaul.engine import Constraints

_ids = itertools.count(1)


class ScriptedChatModel(BaseChatModel):
    """Replays `script` (AIMessage | Exception | callable(messages) -> AIMessage). An empty script is an error the
    test sees as `overrun`; `seen` keeps every prompt for assertions."""

    label: str = "model"
    script: list[Any] = Field(default_factory=list)
    seen: list[Any] = Field(default_factory=list)
    overrun: int = 0
    delay_s: float = 0.0
    before: Any = None
    bound: list[Any] = Field(default_factory=list)       # (tool names, tool_choice) of every bind_tools call

    def bind_tools(self, tools: Any, *, tool_choice: Any = None, **kwargs: Any) -> "ScriptedChatModel":
        self.bound.append(([getattr(t, "name", None) or t.__name__ for t in tools], tool_choice))
        return self

    def _next(self, messages: list[Any]) -> Any:
        if not self.script:
            self.overrun += 1
            raise RuntimeError(f"{self.label}: no scripted reply left")
        return self.script.pop(0)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):  # type: ignore[override]
        self.seen.append(messages)
        if self.before is not None:
            self.before()
        if self.delay_s:
            time.sleep(self.delay_s)
        item = self._next(messages)
        if callable(item) and not isinstance(item, AIMessage):
            item = item(messages)
        if isinstance(item, BaseException):
            raise item
        return ChatResult(generations=[ChatGeneration(message=item)])

    @property
    def _llm_type(self) -> str:
        return f"scripted-{self.label}"


def payload_of(messages: list[Any]) -> dict[str, Any]:
    """The turn's JSON input ({message, context}): the last HumanMessage that is a JSON object (earlier ones are chat
    history, and a retry nudge is plain text)."""
    for m in reversed(messages):
        if isinstance(m, HumanMessage):
            try:
                out = json.loads(m.content)
            except ValueError:
                continue
            if isinstance(out, dict):
                return out
    raise AssertionError("no JSON turn input among the messages")


def read_result(messages: list[Any]) -> dict[str, Any]:
    """The read_message tool result the agent was given (facts, driver_context, current_slot_check)."""
    for m in reversed(messages):
        if isinstance(m, ToolMessage) and m.name == "read_message":
            return json.loads(m.content)
    raise AssertionError("no read_message result among the messages")


def call(name: str, **args: Any) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": f"call_{next(_ids)}",
                                              "type": "tool_call"}])


def calls(*messages: AIMessage) -> AIMessage:
    """Several tool calls in one round (one model message)."""
    return AIMessage(content="", tool_calls=[tc for m in messages for tc in m.tool_calls])


def read(**fields: Any) -> AIMessage:
    return call("read_message", **fields)


def finish(decision: str, *needs: str, **kw: Any) -> AIMessage:
    return call("finish_turn", decision=decision, ask=needs[0] if needs else None, **kw)


def check(sid: str, eta: str, conf: str, lf: str | None = None) -> AIMessage:
    return call("check_current_slot", shipment_id=sid, eta=eta, confidence=conf,
                **({"latest_finish": lf} if lf else {}))


def search(sid: str, eta: str, conf: str, lf: str | None = None) -> AIMessage:
    return call("search_options", shipment_id=sid, eta=eta, confidence=conf, **({"latest_finish": lf} if lf else {}))


def escalate(reason: str, summary: str = "Driver needs the coordinator.") -> AIMessage:
    return call("escalate", reason_code=reason, summary=summary)


def status(sid: str) -> AIMessage:
    return call("get_booking_status", shipment_id=sid)


def with_reply(items: list[Any], replies: list[str]) -> list[Any]:
    """Give each finish_turn call without a reply the next scripted reply text."""
    todo = list(replies)
    out = []
    for m in items:
        if todo and isinstance(m, AIMessage):
            for tc in m.tool_calls:
                if tc["name"] == "finish_turn" and "reply" not in tc["args"]:
                    tc["args"]["reply"] = todo.pop(0)
        out.append(m)
    assert not todo, "more replies scripted than finish_turn calls"
    return out


class Fakes:
    def __init__(self, model: Any = None, budget_s: float | None = None, turn_budget_s: float | None = None) -> None:
        self.model = model if model is not None else ScriptedChatModel(label="agent")
        self.agents: AgentSet = make_agents(self.model, budget_s=budget_s, turn_budget_s=turn_budget_s)

    def load(self, x: dict[str, Any] | None, ex: list[Any] | None, say: list[str] | None) -> None:
        """Script one turn: read_message(x) when the model is asked to read the message (x given), then `ex`."""
        items = ([read(**x)] if x is not None else []) + with_reply(list(ex or []), list(say or []))
        if items:
            assert isinstance(self.model, ScriptedChatModel), f"cannot script {type(self.model).__name__}"
            self.model.script.extend(items)

    def assert_consumed(self) -> None:
        if isinstance(self.model, ScriptedChatModel):
            assert self.model.overrun == 0, "the agent model was called more often than scripted"
            assert not self.model.script, f"the agent left {len(self.model.script)} scripted replies unused"


class Chat:
    """One driver's session over the real orchestrator with fake models. Re-checks every offered option the moment
    it is shown (metric: options later infeasible)."""

    _ids = itertools.count(1)

    def __init__(self, conn: sqlite3.Connection, driver_id: str, fakes: Fakes | None = None) -> None:
        self.conn, self.driver_id = conn, driver_id
        self.f = fakes or Fakes()
        self.infeasible_options = 0
        self.checked_offers: set[str] = set()
        self.r = agent.start_or_resume(conn, driver_id, agents=self.f.agents)
        self._audit()

    def say(self, text: str, x: dict[str, Any] | None = None, ex: list[Any] | None = None,
            reply_with: list[str] | None = None, cmid: str | None = None, strict: bool = True) -> dict[str, Any]:
        self.f.load(x, ex, reply_with)
        self.r = agent.handle_message(self.conn, self.driver_id, text, cmid or f"c{next(self._ids)}",
                                      agents=self.f.agents)
        if strict:
            self.f.assert_consumed()
        self._audit()
        return self.r

    def act(self, action: dict[str, Any], ex: list[Any] | None = None, cmid: str | None = None,
            reply_with: list[str] | None = None) -> dict[str, Any]:
        self.f.load(None, ex, reply_with)
        self.r = agent.handle_action(self.conn, self.driver_id, action, cmid or f"c{next(self._ids)}",
                                     agents=self.f.agents)
        self.f.assert_consumed()
        self._audit()
        return self.r

    def book(self, index: int = 0, offer: dict[str, Any] | None = None) -> dict[str, Any]:
        offer = offer or self.offer()
        return self.act({"type": "book", "slot_id": offer["options"][index]["slot_id"], "offer_id": offer["offer_id"]})

    def confirm(self, token: str | None = None) -> dict[str, Any]:
        token = token or (self.r["pending_confirmation"] or {}).get("token")
        return self.act({"type": "confirm_booking", "token": token})

    def offer(self) -> dict[str, Any]:
        offers = [m for m in self.r["messages"] if m["kind"] == "options"]
        assert offers, "no options were offered"
        return offers[-1]

    def new_texts(self) -> list[str]:
        ids = set(self.r["new_message_ids"])
        return [m["text"] for m in self.r["messages"] if m["id"] in ids and m["from"] == "agent"]

    def last(self) -> str:
        texts = self.new_texts()
        assert texts, "the agent did not reply"
        return texts[-1]

    def _audit(self) -> None:
        for m in self.r["messages"]:
            if m["kind"] != "options" or m["offer_id"] in self.checked_offers:
                continue
            self.checked_offers.add(m["offer_id"])
            off = row(self.conn, "SELECT * FROM offer_log WHERE offer_id=?", (m["offer_id"],))
            assert off is not None
            cons = Constraints.from_json(json.loads(off["constraints_json"]))
            shp = engine.load_shipment(self.conn, off["shipment_id"])
            for o in m["options"]:
                if not engine.check_slot(self.conn, shp, o["slot_id"], cons).ok:
                    self.infeasible_options += 1

    def data(self) -> dict[str, Any]:
        st = chat_store(self.conn).load(self.r["thread_id"])
        assert st is not None
        return {**st.data, **st.sweep}


def all_messages(conn: sqlite3.Connection, thread_id: str) -> list[ChatMessage]:
    """Every message stored for the thread, duplicates included, in insert order (store.messages hides duplicates)."""
    return [ChatMessage(r["chat_message_id"], r["thread_id"], r["sender_type"], r["message_text"], r["message_ts"],
                        is_duplicate=bool(r["is_duplicate"]), parsed_intent=r["parsed_intent"], seq=r["seq"])
            for r in conn.execute("SELECT rowid AS seq, * FROM chat_messages WHERE thread_id=? ORDER BY rowid",
                                  (thread_id,))]


def relocate_driver_messages(conn: sqlite3.Connection, src: str, dst: str) -> None:
    """Move the driver's messages of one thread to another (the duplicate window spans a driver's threads)."""
    conn.execute("UPDATE chat_messages SET thread_id=? WHERE thread_id=? AND sender_type='DRIVER'", (dst, src))


def appointments_snapshot(conn: sqlite3.Connection) -> list[tuple]:
    return [tuple(r) for r in conn.execute("SELECT * FROM appointments ORDER BY appointment_id").fetchall()]


