"""Strip payment and credential data out of anything we persist as memory.

Applied to the summary and the facts row — the two things that get written once
and then re-sent on every later reply. The raw archive keeps what was actually
said; memory should not.
"""

from __future__ import annotations

import re
from typing import Any, Dict

_PLACEHOLDER = "[redacted]"

# 13–19 digits, optionally split by spaces or dashes. Luhn-checked below so
# order numbers and long phone numbers survive.
_CARD = re.compile(r"\b(?:\d[ -]?){12,18}\d\b")

# "cvv 123", "pin: 4321", "otp is 998211", "password hunter2"
_SECRET = re.compile(
    r"\b(cvv|cvc|pin|otp|password|passcode|upi\s*pin)\b\s*(?:is|:|=)?\s*\S+",
    re.IGNORECASE,
)


def _luhn(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        n = ord(ch) - 48
        if alt:
            n *= 2
            if n > 9:
                n -= 9
        total += n
        alt = not alt
    return total % 10 == 0


def _card_sub(match: re.Match) -> str:
    digits = re.sub(r"[ -]", "", match.group(0))
    return _PLACEHOLDER if _luhn(digits) else match.group(0)


def redact(text: str) -> str:
    if not text:
        return ""
    cleaned = _CARD.sub(_card_sub, str(text))
    return _SECRET.sub(lambda m: f"{m.group(1)} {_PLACEHOLDER}", cleaned)


def redact_facts(facts: Dict[str, Any]) -> Dict[str, Any]:
    """Recursively clean a facts dict before it is written."""
    out: Dict[str, Any] = {}
    for key, value in facts.items():
        if isinstance(value, dict):
            out[key] = redact_facts(value)
        elif isinstance(value, list):
            out[key] = [redact(v) if isinstance(v, str) else v for v in value]
        elif isinstance(value, str):
            out[key] = redact(value)
        else:
            out[key] = value
    return out
