"""Shared LLM plumbing for the driver-chat agent in setuhaul/agents/.

There is no offline mode (user decision 2026-11-26). The driver chat needs OPENROUTER_API_KEY; without it
`llm_mode()` returns "unconfigured" and the server answers the driver routes with 503.

Every model call goes through `call_model`: LangChain ChatOpenAI pointed at OpenRouter, 8 s timeout, no client
retries. A timeout, an outage or a reply slower than the budget raises AgentUnavailable, which the orchestrator turns
into an honest hand-off plus an AGENT_FAILURE card. Nothing is ever booked on that path (R2).

Env: OPENROUTER_API_KEY (required), SETUHAUL_AGENT_MODEL (default anthropic/claude-sonnet-5.5; the old
     SETUHAUL_EXEC_MODEL is read when it is unset), SETUHAUL_LLM_TIMEOUT_S (per call, default 8),
     SETUHAUL_TURN_BUDGET_S (the whole turn, default 25), SETUHAUL_REASONING_EFFORT (none | minimal | low | medium |
     high | default; default low: sent as OpenRouter's `reasoning.effort`, so a thinking model spends less time
     before answering; "default" sends nothing and leaves the provider's own setting).
"""

from __future__ import annotations

import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from typing import Any, TypeVar

from pydantic import BaseModel

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_AGENT_MODEL = "anthropic/claude-sonnet-5.5"

M = TypeVar("M", bound=BaseModel)


class AgentUnavailable(Exception):
    """A model timed out, is down, returned unusable output twice, or ran past its step budget."""


class LLMUnconfigured(RuntimeError):
    """OPENROUTER_API_KEY is not set. The driver chat cannot run (there is no offline mode)."""


def llm_mode() -> str:
    return "openrouter" if os.environ.get("OPENROUTER_API_KEY") else "unconfigured"


def timeout_s() -> float:
    return float(os.environ.get("SETUHAUL_LLM_TIMEOUT_S", 8))


def turn_budget_s() -> float:
    """The whole driver turn (every model call and retry together) must finish inside this."""
    return float(os.environ.get("SETUHAUL_TURN_BUDGET_S", 25))


def agent_model_name() -> str:
    """SETUHAUL_AGENT_MODEL, else the old SETUHAUL_EXEC_MODEL (kept as a fallback), else the default."""
    return os.environ.get("SETUHAUL_AGENT_MODEL") or os.environ.get("SETUHAUL_EXEC_MODEL") or DEFAULT_AGENT_MODEL


REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high")


def reasoning_effort() -> str | None:
    """The reasoning effort sent with every call, or None to leave the provider default. Unknown values fail loudly
    at startup rather than being silently ignored."""
    v = (os.environ.get("SETUHAUL_REASONING_EFFORT") or "low").strip().lower()
    if v == "default":
        return None
    if v not in REASONING_EFFORTS:
        raise ValueError(f"SETUHAUL_REASONING_EFFORT={v!r}: use one of {', '.join(REASONING_EFFORTS)} or default")
    return v


def agent_model(*, temperature: float = 0) -> Any:
    """ChatOpenAI against OpenRouter. Raises LLMUnconfigured without a key."""
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        raise LLMUnconfigured("OPENROUTER_API_KEY is not set")
    from langchain_openai import ChatOpenAI

    effort = reasoning_effort()
    return ChatOpenAI(model=agent_model_name(), base_url=OPENROUTER_BASE_URL, api_key=key, timeout=timeout_s(),
                      max_retries=0, temperature=temperature,
                      extra_body={"reasoning": {"effort": effort}} if effort else None)


def _is_timeout(exc: BaseException) -> bool:
    return isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower()


def _is_outage(exc: BaseException) -> bool:
    return type(exc).__name__ in {"APIConnectionError", "APIStatusError", "RateLimitError", "InternalServerError",
                                  "AuthenticationError", "PermissionDeniedError", "NotFoundError", "ConnectError",
                                  "ServiceUnavailableError", "BadRequestError"} \
        or isinstance(exc, (ConnectionError, OSError))


def bind(model: Any, tools: list[Any], *, tool_choice: str | None = None) -> Any:
    """model.bind_tools(...); a model without tool calling is used as is (its JSON text is parsed instead)."""
    try:
        return model.bind_tools(tools, tool_choice=tool_choice) if tool_choice else model.bind_tools(tools)
    except NotImplementedError:
        return model


# Model calls run on worker threads so the budget is a real wall-clock deadline. The HTTP client's own timeout only
# fires after that long with NO bytes; a reply that keeps trickling in can run far past it (seen: 19 s on an 8 s
# budget). A call past its deadline is abandoned: its thread finishes in the background and the result is dropped.
_POOL = ThreadPoolExecutor(max_workers=16, thread_name_prefix="setuhaul-llm")


def call_model(runnable: Any, messages: list[Any], *, budget_s: float, what: str) -> Any:
    """One model call. Timeout / outage / a reply slower than the budget -> AgentUnavailable, raised at the budget,
    not after it. Any other error is returned to the caller as a ValueError (bad output, the caller may retry once)."""
    started = time.monotonic()
    future = _POOL.submit(runnable.invoke, messages)
    try:
        out = future.result(timeout=budget_s)
    except FutureTimeout as exc:
        future.cancel()
        raise AgentUnavailable(f"{what} took longer than the {budget_s:g} s budget") from exc
    except BaseException as exc:  # noqa: BLE001 - classified below
        if _is_timeout(exc):
            raise AgentUnavailable(f"{what} timed out: {exc}") from exc
        if _is_outage(exc):
            raise AgentUnavailable(f"{what}: model unavailable: {type(exc).__name__}: {exc}") from exc
        raise ValueError(f"{what}: model error {type(exc).__name__}: {exc}") from exc
    if time.monotonic() - started > budget_s:
        raise AgentUnavailable(f"{what} took longer than the {budget_s:g} s budget")
    return out


_JSON = re.compile(r"\{.*\}", re.S)


def parse_structured(msg: Any, schema: type[M]) -> M:
    """The schema object from a tool call named like the schema (or the only tool call), else from JSON text.
    Raises ValueError / pydantic.ValidationError when neither is usable."""
    calls = list(getattr(msg, "tool_calls", None) or [])
    if calls:
        call = next((c for c in calls if c.get("name") == schema.__name__), calls[0] if len(calls) == 1 else None)
        if call is None:
            raise ValueError(f"expected a {schema.__name__} call, got {[c.get('name') for c in calls]}")
        return schema(**(call.get("args") or {}))
    content = getattr(msg, "content", msg)
    if isinstance(content, list):
        content = "".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in content)
    m = _JSON.search(str(content or ""))
    if not m:
        raise ValueError(f"no {schema.__name__} in the reply: {str(content)[:120]!r}")
    return schema(**json.loads(m.group(0)))


_GUARD_TOKENS = re.compile(r"\b(\d{1,2}[:.]\d{2}|D\d+|SHP\d+|ORD-\d{6}-\d{3}|SH-\d{4})\b")


def guard_tokens(text: str) -> set[str]:
    """Times, dock codes, load ids, order references and slip numbers in a text (11.20 counts as 11:20)."""
    out = set()
    for m in _GUARD_TOKENS.finditer(text):
        tok = m.group(1).replace(".", ":")
        if ":" in tok and len(tok) == 4:
            tok = "0" + tok
        out.add(tok)
    return out
