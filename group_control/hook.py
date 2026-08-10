"""pre_gateway_dispatch hook — the plugin answers WhatsApp, Hermes never does.

Every WhatsApp message is archived here and then skipped, so the Hermes agent
is not dispatched for it. That is what keeps Hermes's global cross-session
memory out of customer conversations: it never sees them at all.

Other platforms (CLI, Telegram, …) are left alone — Hermes still works as your
own assistant there.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from .brain import generate_reply, update_memory
from .commands import handle_gc_command_for_source
from .ingest import ingest_message, is_whatsapp_message
from .policy import should_reply
from .ratelimit import RateLimiter
from .state import get_chat_store, get_state, record_bot_reply
from .reply import schedule_ai_reply, schedule_reply

logger = logging.getLogger(__name__)


def _source_field(event, name: str) -> str:
    source = getattr(event, "source", None)
    if source is None:
        return ""
    value = getattr(source, name, None)
    if value is None:
        return ""
    if name == "platform":
        value = getattr(value, "value", value)
    return str(value)


def _skip(reason: str) -> Dict[str, Any]:
    return {"action": "skip", "reason": f"group-control-{reason}"}


def on_pre_gateway_dispatch(event, gateway=None, session_store=None, **kwargs) -> Optional[Dict[str, Any]]:
    if not is_whatsapp_message(event):
        return None

    mode = "observe"
    ingest_ok = False
    try:
        mode, _chat_type, ingest_ok = ingest_message(event)
    except Exception as exc:
        logger.exception("group-control: ingest failed: %s", exc)

    chat_id = _source_field(event, "chat_id")

    if event.get_command() == "gc":
        confirmation = handle_gc_command_for_source(
            raw_args=event.get_command_args(),
            user_id=_source_field(event, "user_id"),
            chat_id=chat_id,
            platform=_source_field(event, "platform"),
        )
        if confirmation is not None:
            schedule_reply(gateway, event, confirmation)
            return _skip("gc-command")
        # Not an admin: fall through and treat it as an ordinary message.

    if ingest_ok and should_reply(mode, event):
        cfg, _ = get_state()
        store = get_chat_store(chat_id)

        if _is_our_own_echo(store, event):
            # The bridge handed us back something we just said. Answering it
            # would start a loop, and a looping number gets banned.
            logger.warning("group-control: ignoring echo of our own reply")
            return _skip("echo")

        def after_send(reply, status: str) -> None:
            record_bot_reply(
                chat_id, reply.text, reply.tokens_in, reply.tokens_out, status
            )
            # Off the customer's critical path: they already have their answer.
            update_memory(store, cfg)

        schedule_ai_reply(
            gateway,
            event,
            build=lambda: generate_reply(store, cfg),
            after=after_send,
            allow=_limiter(cfg).allow,
            delay_s=cfg.reply_delay_s,
            max_wait_s=cfg.reply_max_wait_s,
        )

    return _skip(mode)


def _is_our_own_echo(store, event) -> bool:
    """Loop guard that does not depend on how the bridge labels messages.

    If the incoming text is exactly what we last said in this chat, it came
    from us, whatever the envelope claims.
    """
    incoming = str(getattr(event, "text", "") or "").strip()
    if not incoming:
        return False
    return incoming == store.last_bot_reply().strip()


_rate_limiter = None


def _limiter(cfg) -> RateLimiter:
    global _rate_limiter
    if _rate_limiter is None:
        _rate_limiter = RateLimiter(
            per_chat=cfg.max_replies_per_chat, overall=cfg.max_replies_overall
        )
    return _rate_limiter
