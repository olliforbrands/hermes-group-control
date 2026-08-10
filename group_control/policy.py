"""Per-chat mode decides whether the plugin answers.

The Hermes agent is never dispatched either way — the hook always skips — so
these modes only choose between staying silent and generating a reply here.
"""

from __future__ import annotations

from .mention import is_bot_mentioned

MODE_OBSERVE = "observe"
MODE_MENTION = "mention"
MODE_SUPPORT = "support"


def should_reply(mode: str, event) -> bool:
    mode = (mode or MODE_OBSERVE).strip().lower()
    if mode == MODE_SUPPORT:
        return True
    if mode == MODE_MENTION:
        return is_bot_mentioned(event)
    return False
