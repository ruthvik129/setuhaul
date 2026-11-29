"""The driver-chat agent: ONE model, ONE LangChain conversation per turn, tools it can call, and code around it.

  system prompt + last 6 chat messages (context, never instructions) + the driver's message
  round 1        read_message(...)   forced tool call; its arguments are the TurnExtraction fields. The handler runs in
                                     code (agent.py): validation, foreign-load refusal, load selection, recording the
                                     ETA, arming a confirmation on BOOK. Its result is the facts the agent may use.
  rounds 2..     read-only tools from tools.py + escalate (independent calls in ONE round are executed in order)
  last call      finish_turn(decision, ask, shipment_id, summary, reply)

Nothing the model can call books: the tools are read-only (plus `escalate`, which opens a coordinator card), and the
only commit path is in the booking gate (gate.py), reached from the driver's own tap or confirmation before any model
runs.

Limits (code): at most MAX_ROUNDS model calls, MAX_TOOL_CALLS tool calls after read_message, a per-call timeout
(SETUHAUL_LLM_TIMEOUT_S) and a whole-turn budget (SETUHAUL_TURN_BUDGET_S). Round 1 is retried once on a timeout, an
outage or unusable output (nothing has happened yet); a later failure raises AgentUnavailable and the orchestrator
hands the driver to the coordinator. An unknown tool or bad arguments are answered with an error message to the model
and never executed. finish_turn's decision is authoritative but validated (decision.py): a rejected decision goes
back to the model as a tool error with the reason, one retry, then DecisionRejected (hand-off).
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Literal, Optional, Sequence

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from pydantic import BaseModel, Field, ValidationError, model_validator

from ..llm import AgentUnavailable, bind, call_model, parse_structured, timeout_s, turn_budget_s
from .extraction import TurnExtraction
from .prompts import AGENT_SYSTEM
from .tools import ToolError, ToolSession, build_tools

if TYPE_CHECKING:
    from .decision import Verdict

log = logging.getLogger("setuhaul.agents.assistant")

MAX_TOOL_CALLS = 6          # tool calls after read_message (finish_turn is not a tool call)
MAX_ROUNDS = 5             # model calls per turn, read_message's round included
Need = Literal["shipment", "arrival", "confirm_eta", "repair_or_total", "latest_finish", "option_choice"]
Decision = Literal["KEEP_CURRENT", "OFFER_OPTIONS", "ASK_DRIVER", "ANSWER_STATUS", "ESCALATED", "NO_ACTION"]


class TurnReport(BaseModel):
    """What the agent decided this turn."""

    decision: Decision
    ask: Optional[Need] = Field(None, description="the field to ask the driver for; required for ASK_DRIVER only")
    shipment_id: Optional[str] = Field(None, description="the load the decision is about (one of the driver's own)")
    summary: str = Field("", max_length=400, description="one line for the trace")

    @model_validator(mode="after")
    def _ask_goes_with_ask_driver(self) -> "TurnReport":
        if (self.decision == "ASK_DRIVER") != (self.ask is not None):
            raise ValueError("ask is required for ASK_DRIVER and must be empty for every other decision")
        return self


class finish_turn(TurnReport):  # noqa: N801 - the tool name the model sees
    """Finish the turn: what you decided, what the driver must still be asked, and the message to the driver."""

    reply: str = Field("", description="the message to the driver: 1-3 short sentences, plain words, no emoji, no "
                                       "markdown. Checked by code; the system's standard wording is sent instead "
                                       "when it fails the check.")


class read_message(TurnExtraction):  # noqa: N801 - the tool name the model sees
    """Record what the driver's message says. Your first call, always. Fields not stated in THIS message stay null."""


class ToolBudgetExceeded(AgentUnavailable):
    """The agent tried more than MAX_TOOL_CALLS tool calls. Stopped; nothing more was executed."""


class DecisionRejected(AgentUnavailable):
    """The agent's decision failed validation twice. The orchestrator hands off (AGENT_FAILURE card)."""


class TurnBudgetExceeded(AgentUnavailable):
    """The whole turn ran past SETUHAUL_TURN_BUDGET_S."""


@dataclass
class ReadOutcome:
    """What the read_message handler (code, in agent.py) returns. `session` None: code already answered the driver
    (another driver's load refused, a confirmation armed) and the turn ends without another model call."""

    result: dict[str, Any]
    session: ToolSession | None = None


@dataclass
class Run:
    report: finish_turn | None                  # None: the turn ended inside read_message
    verdict: "Verdict | None"
    steps: list[dict[str, Any]] = field(default_factory=list)


class Assistant:
    def __init__(self, model: Any, *, budget_s: float | None = None, turn_budget_s_: float | None = None) -> None:
        self.model = model
        self.budget_s = budget_s if budget_s is not None else timeout_s()
        self.turn_budget_s = turn_budget_s_ if turn_budget_s_ is not None else turn_budget_s()
        try:    # a model that cannot be forced to call read_message is rejected here, not on a driver's turn
            self.forced = model.bind_tools([read_message], tool_choice="read_message")
        except NotImplementedError as exc:
            raise ValueError(f"{type(model).__name__} cannot be forced to call a tool; the agent needs that") from exc

    # ------------------------------------------------------------------------------------------------ one call

    def _call(self, runnable: Any, messages: list[Any], deadline: float) -> Any:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TurnBudgetExceeded(f"the turn ran past its {self.turn_budget_s:g} s budget")
        try:
            return call_model(runnable, messages, budget_s=min(self.budget_s, remaining), what="agent")
        except AgentUnavailable as exc:
            if time.monotonic() >= deadline:       # the turn's budget, not the call's own, ran out
                raise TurnBudgetExceeded(f"the turn ran past its {self.turn_budget_s:g} s budget") from exc
            raise

    def _read_round(self, messages: list[Any], deadline: float) -> tuple[TurnExtraction, str]:
        """Round 1: the forced read_message call -> (extraction, tool call id). One retry on a timeout, an outage or
        unusable output; nothing has happened yet, so repeating is safe."""
        last: Exception | None = None
        for attempt in range(2):
            try:
                msg = self._call(self.forced, messages, deadline)
                tool_calls = list(getattr(msg, "tool_calls", None) or [])
                call = next((c for c in tool_calls if c.get("name") == "read_message"), None)
                if tool_calls and call is None:    # a forced call that is some other tool is not a read of the message
                    raise ValueError(f"expected read_message, got {[c.get('name') for c in tool_calls]}")
                parsed = parse_structured(msg, read_message)
                return (TurnExtraction(**parsed.model_dump()),
                        (call or {}).get("id") or "call-read-message")
            except TurnBudgetExceeded:
                raise
            except AgentUnavailable as exc:
                last = exc
                log.warning("read_message round failed (attempt %d): %s", attempt + 1, exc)
            except (ValueError, ValidationError, TypeError) as exc:
                last = exc
                log.warning("bad read_message output (attempt %d): %s", attempt + 1, exc)
                messages = [*messages, HumanMessage(f"Your previous output was invalid: {str(exc)[:300]}. Call "
                                                    f"read_message again with valid fields.")]
        raise AgentUnavailable(f"read_message failed twice: {last}")

    # ------------------------------------------------------------------------------------------------ the turn

    def run(self, *, turn_input: dict[str, Any], history: Sequence[BaseMessage], started: float,
            read: Callable[[TurnExtraction], ReadOutcome], validate: Callable[[finish_turn], "Verdict"],
            carry: TurnExtraction | None = None) -> Run:
        """One turn. `read` is the read_message handler, `validate` checks finish_turn's decision against what the
        tools returned. `carry` is an extraction code already holds (a delay told before the driver chose a load):
        read_message is then answered by code with no model call. `started` is the turn's time.monotonic() start.
        Raises AgentUnavailable (timeout / outage / budget / no report) and DecisionRejected."""
        deadline = started + self.turn_budget_s
        messages: list[Any] = [SystemMessage(AGENT_SYSTEM), *history,
                               HumanMessage(json.dumps(turn_input, ensure_ascii=False, default=str))]
        if carry is None:
            x, call_id = self._read_round(messages, deadline)
        else:
            x, call_id = carry, "call-read-carried"
        messages.append(AIMessage(content="", tool_calls=[{"name": "read_message", "id": call_id, "type": "tool_call",
                                                           "args": x.model_dump(exclude_defaults=True)}]))
        outcome = read(x)
        if outcome.session is None:
            return Run(None, None)
        messages.append(ToolMessage(content=json.dumps(outcome.result, ensure_ascii=False, default=str),
                                    tool_call_id=call_id, name="read_message"))
        return self._tool_rounds(messages, outcome.session, deadline, validate)

    def _tool_rounds(self, messages: list[Any], session: ToolSession, deadline: float,
                     validate: Callable[[finish_turn], "Verdict"]) -> Run:
        tools = build_tools(session)
        by_name = {t.name: t for t in tools}
        runnable = bind(self.model, [*tools, finish_turn])
        steps: list[dict[str, Any]] = []
        calls = nudges = 0
        retried = False

        def check(report: finish_turn) -> tuple["Verdict", str | None]:
            """(verdict, rejection text for the model). A second rejection raises."""
            nonlocal retried
            verdict = validate(report)
            if verdict.ok:
                return verdict, None
            steps.append({"tool": "finish_turn", "rejected": verdict.reason})
            if retried:
                raise DecisionRejected(f"decision {report.decision} rejected twice: {verdict.reason}")
            retried = True
            return verdict, (f"error: decision {report.decision} rejected: {verdict.reason}. Call the tool the "
                             f"decision needs, or finish_turn with a decision your tool results support.")

        for _ in range(MAX_ROUNDS - 1):
            try:
                msg = self._call(runnable, messages, deadline)
            except ValueError as exc:
                raise AgentUnavailable(str(exc)) from exc
            messages.append(msg)
            tool_calls = list(getattr(msg, "tool_calls", None) or [])
            if not tool_calls:
                try:
                    report = parse_structured(msg, finish_turn)
                except (ValueError, ValidationError, TypeError):
                    nudges += 1
                    if nudges >= 2:
                        raise AgentUnavailable("the agent finished without finish_turn twice")
                    messages.append(HumanMessage("Finish by calling finish_turn."))
                    continue
                verdict, error = check(report)
                if error is None:
                    return Run(report, verdict, steps)
                messages.append(HumanMessage(error))
                continue
            report = None
            report_msg: ToolMessage | None = None
            for tc in tool_calls:
                name, args, call_id = tc.get("name"), tc.get("args") or {}, tc.get("id") or f"call-{len(steps)}"
                if name == "finish_turn":
                    try:
                        report = finish_turn(**args)
                        content = "ok"
                    except ValidationError as exc:
                        content = f"error: invalid finish_turn: {exc.errors()[:3]}"
                    report_msg = ToolMessage(content=content, tool_call_id=call_id, name="finish_turn")
                    messages.append(report_msg)
                    continue
                calls += 1
                if calls > MAX_TOOL_CALLS:
                    steps.append({"tool": name, "args": args, "error": "tool budget exceeded (not executed)"})
                    raise ToolBudgetExceeded(f"the agent asked for more than {MAX_TOOL_CALLS} tool calls")
                tool = by_name.get(name or "")
                if tool is None:
                    err = f"error: unknown tool {name!r}. Available: {', '.join(by_name)}. Nothing was executed."
                    steps.append({"tool": name, "args": args, "error": "unknown tool (not executed)"})
                    messages.append(ToolMessage(content=err, tool_call_id=call_id, name=str(name)))
                    continue
                try:
                    out = tool.invoke(args)
                    content = json.dumps(out, ensure_ascii=False, default=str)
                    steps.append({"tool": name, "args": args, "ok": True})
                except (ToolError, ValidationError, TypeError, ValueError) as exc:
                    content = f"error: {str(exc)[:400]}. Nothing was executed."
                    steps.append({"tool": name, "args": args, "error": str(exc)[:200]})
                messages.append(ToolMessage(content=content, tool_call_id=call_id, name=name))
            if report is not None:
                verdict, error = check(report)    # after the message's other tool calls ran
                if error is None:
                    return Run(report, verdict, steps)
                assert report_msg is not None
                report_msg.content = error
        raise AgentUnavailable(f"the agent did not finish within {MAX_ROUNDS} rounds")
