"""Driver-chat agent. The orchestrator (setuhaul/agent.py) is plain Python around ONE tool-calling LLM agent.

    assistant.py    the agent: forced read_message, read-only tools (+ escalate), finish_turn(decision + reply)
    extraction.py   TurnExtraction (the read_message arguments) and its code validation
    reply_guard.py  check_reply: may the agent's own words go to the driver? (code)
    tools.py        the agent's tool registry (no capacity write)
    decision.py     validation of finish_turn's decision against this turn's tool results (code)
    gate.py         the booking gate + commit_booking (reachable only from driver taps / confirmations)
    prompts.py      the one system prompt
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .. import llm
from .assistant import Assistant


@dataclass
class AgentSet:
    assistant: Assistant
    mode: str = "openrouter"


def make_agents(model: Any, *, budget_s: float | None = None, turn_budget_s: float | None = None,
                mode: str = "openrouter") -> AgentSet:
    """Build the agent from a chat model (tests inject a LangChain fake model here)."""
    return AgentSet(Assistant(model, budget_s=budget_s, turn_budget_s_=turn_budget_s), mode)


_cache: dict[tuple[str, ...], AgentSet] = {}


def get_agents() -> AgentSet:
    """The production agent on OpenRouter. Raises llm.LLMUnconfigured without OPENROUTER_API_KEY."""
    import os

    if llm.llm_mode() != "openrouter":
        raise llm.LLMUnconfigured("OPENROUTER_API_KEY is not set; the driver chat has no offline mode")
    key = (os.environ.get("OPENROUTER_API_KEY", ""), llm.agent_model_name(), os.environ.get("SETUHAUL_LLM_TIMEOUT_S", ""),
           os.environ.get("SETUHAUL_TURN_BUDGET_S", ""), os.environ.get("SETUHAUL_REASONING_EFFORT", ""))
    if key not in _cache:
        _cache[key] = make_agents(llm.agent_model())
    return _cache[key]


def warm_up() -> dict[str, float | str]:
    """Open the connection to the model before the first driver message. The first call after a server start pays
    for client setup, TLS and the provider's cold path, and has gone past the 8 s budget (an honest hand-off, but a
    needless one). One tiny request on the SAME cached client the agent uses. Never raises: returns the seconds it
    took, or the error text."""
    import time

    from langchain_core.messages import HumanMessage

    try:
        agents = get_agents()
    except Exception as exc:  # noqa: BLE001 - no key: nothing to warm
        return {"skipped": f"{type(exc).__name__}: {exc}"}
    started = time.monotonic()
    try:
        agents.assistant.model.invoke([HumanMessage("Reply with the single word: ok")], max_tokens=5)
        return {"agent": round(time.monotonic() - started, 2)}
    except Exception as exc:  # noqa: BLE001 - a failed warm-up only means the first turn may be slow
        return {"agent": f"{type(exc).__name__}: {str(exc)[:120]}"}
