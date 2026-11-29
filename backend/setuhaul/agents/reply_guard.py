"""The reply guard: code that decides whether the agent's own words may go to the driver.

The agent writes the driver-facing `reply` in its last call (finish_turn). Earlier chat messages are context for tone
and for not repeating itself, never a fact source: the guard checks the reply against this message's facts and the
code-written draft only, so a time or dock copied from an old message is rejected.

check_reply (applied to the turn's main message before it is stored):
  1. every time / dock code / SHP id / ORD reference / slip number in the reply appears in the facts or the draft,
     and every one in the draft is kept, except example values the draft marks as examples (the "12:30" in
     "a time like 12:30"): those may be used or left out, never required;
  2. no "booked / confirmed / reserved" claim unless facts.booking_committed is true (a booking committed by code) or
     the code-written draft itself says so;
  3. 1-600 characters.
A rejected reply is replaced by the draft, the minimal safe template code wrote for that situation. No second model
call is made for it.
"""

from __future__ import annotations

import json
import re
from typing import Any

from ..llm import guard_tokens

_CLAIM = re.compile(r"\b(booked|confirmed|reserved|locked in|is yours|book ho gaya|ho gaya book)\b|बुक हो गया",
                    re.I)


def check_reply(text: str, facts: dict[str, Any], draft: str, *, examples: frozenset[str] = frozenset()) -> str | None:
    """None when the reply passes the guard, else the reason. `examples` are tokens of the draft that only illustrate
    an answer format; the reply need not keep them."""
    if not text or len(text) > 600:
        return "empty or longer than 600 characters"
    allowed = guard_tokens(json.dumps(facts, ensure_ascii=False, default=str)) | guard_tokens(draft)
    found = guard_tokens(text)
    extra = sorted(found - allowed)
    if extra:
        return f"mentions {', '.join(extra)}, which is not in the facts"
    missing = sorted(guard_tokens(draft) - found - guard_tokens(" ".join(examples)))
    if missing:
        return f"drops {', '.join(missing)} from the draft"
    if _CLAIM.search(text) and not facts.get("booking_committed") and not _CLAIM.search(draft):
        return "claims a booking, but nothing was booked"
    return None
