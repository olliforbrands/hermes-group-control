"""Send WhatsApp (or other platform) replies from sync plugin hooks."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger(__name__)


def _resolve_adapter(gateway: Any, event: Any):
    """Returns (adapter, chat_id) or (None, None)."""
    if not gateway:
        return None, None

    source = getattr(event, "source", None)
    if source is None:
        return None, None

    platform = getattr(source, "platform", None)
    chat_id = getattr(source, "chat_id", None)
    if platform is None or not chat_id:
        return None, None

    adapters = getattr(gateway, "adapters", None) or {}
    adapter = adapters.get(platform)
    if adapter is None:
        logger.warning("group-control: no adapter for platform %s", platform)
        return None, None

    return adapter, str(chat_id)


async def _show_typing(adapter: Any, chat_id: str) -> None:
    """Best effort 'typing…' in the chat.

    Optional on purpose: platforms other than WhatsApp may not offer it, and a
    missing indicator must never cost the customer their reply.
    """
    send_typing = getattr(adapter, "send_typing", None)
    if send_typing is None:
        return
    try:
        await send_typing(chat_id)
    except Exception as exc:
        logger.debug("group-control: typing indicator failed: %s", exc)


def _spawn(coro):
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning("group-control: no event loop, dropping reply")
        coro.close()
        return None
    return loop.create_task(coro)


def schedule_reply(gateway: Any, event: Any, text: str) -> None:
    """Send a fixed string (e.g. a /gc confirmation) without touching the LLM."""
    if not text:
        return
    adapter, chat_id = _resolve_adapter(gateway, event)
    if adapter is None:
        return

    async def _send() -> None:
        try:
            await adapter.send(chat_id, str(text))
        except Exception as exc:
            logger.warning("group-control: failed to send reply: %s", exc)

    _spawn(_send())


# One pending reply per chat. People send "hi" / "do you have hoodies" /
# "size L" as three messages; answering each one separately gives three
# fragmented replies. Waiting for a quiet gap and then reading the archive
# answers the whole burst once, and works whether or not the gateway batches
# upstream. Keyed by chat id, holds task handles only — no chat data.
_pending: Dict[str, "asyncio.Task"] = {}

# When the current burst started, per chat. A debounce alone starves: someone
# typing steadily every few seconds would reset the timer forever and never
# get an answer. The burst deadline caps the total wait.
_burst_start: Dict[str, float] = {}


def schedule_ai_reply(
    gateway: Any,
    event: Any,
    build: Callable[[], Any],
    after: Optional[Callable[[Any, str], None]] = None,
    allow: Optional[Callable[[str], bool]] = None,
    delay_s: float = 0.0,
    max_wait_s: float = 15.0,
) -> None:
    """Wait for the burst to finish, then generate, send, and do upkeep.

    A newer message in the same chat cancels the pending reply and restarts
    the `delay_s` wait — but never past `max_wait_s` from the first message of
    the burst, so a fast typist still gets answered. `build` runs after the
    wait, so it always sees every message that arrived. `after` runs once the
    customer has their answer, never before.
    """
    adapter, chat_id = _resolve_adapter(gateway, event)
    if adapter is None:
        return

    now = time.monotonic()
    previous = _pending.get(chat_id)
    active = previous is not None and not previous.done()
    if not active:
        _burst_start[chat_id] = now

    elapsed = now - _burst_start.get(chat_id, now)
    wait = max(0.0, min(delay_s, max_wait_s - elapsed))

    async def _run() -> None:
        # Straight away, so the customer sees something is happening while we
        # wait out the burst. If this reply is later cancelled or throttled,
        # the indicator simply expires on its own.
        await _show_typing(adapter, chat_id)

        try:
            if wait > 0:
                await asyncio.sleep(wait)
        except asyncio.CancelledError:
            return  # a newer message arrived; that one will answer instead
        _burst_start.pop(chat_id, None)

        if allow is not None and not allow(chat_id):
            return

        # Refresh it: WhatsApp expires 'composing' after a few seconds, and
        # generation starts now.
        await _show_typing(adapter, chat_id)

        loop = asyncio.get_running_loop()
        try:
            reply = await loop.run_in_executor(None, build)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.exception("group-control: reply generation failed: %s", exc)
            return
        if reply is None:
            return

        status = "sent"
        try:
            await adapter.send(chat_id, str(reply.text))
        except Exception as exc:
            logger.warning("group-control: failed to send reply: %s", exc)
            status = "failed"

        if after is not None:
            try:
                await loop.run_in_executor(None, after, reply, status)
            except Exception as exc:
                logger.warning("group-control: post-reply upkeep failed: %s", exc)

    if active:
        previous.cancel()

    task = _spawn(_run())
    if task is None:
        return
    _pending[chat_id] = task
    task.add_done_callback(
        lambda finished: _pending.pop(chat_id, None)
        if _pending.get(chat_id) is finished
        else None
    )
