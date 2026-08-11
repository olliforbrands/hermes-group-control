"""Startup checks — refuse to load half-working.

The dangerous failure after a Hermes upgrade is silent: our hook stops being
called, Hermes answers WhatsApp itself out of its shared memory, and everything
still *looks* fine. We cannot detect that from inside a hook that never runs,
so we do the two things we can:

  * fail loudly at load time if the APIs we depend on have moved (`check_api`)
  * give admins `/gc doctor`, whose ability to answer at all proves the hook
    is still firing

Anything that would make the plugin misbehave is fatal. Anything that only
limits it (no LLM configured, no admins) is a warning.
"""

from __future__ import annotations

import logging
from typing import List, Tuple

logger = logging.getLogger(__name__)

# What we read off the message event and its source.
_EVENT_ATTRS = ("source", "text", "message_id", "get_command", "get_command_args")
_SOURCE_ATTRS = ("platform", "chat_id", "user_id", "chat_name", "chat_type")


def _has_field(cls, name: str) -> bool:
    """Does `cls` really carry this field?

    `hasattr` is not enough: MessageEvent and SessionSource are dataclasses,
    and a field with no default is not a class attribute. Checking hasattr
    alone reports every required field as missing, which would refuse to load
    a perfectly good plugin.
    """
    if hasattr(cls, name):
        return True
    if name in getattr(cls, "__dataclass_fields__", {}):
        return True
    return any(
        name in getattr(base, "__annotations__", {})
        for base in getattr(cls, "__mro__", ())
    )


def check_api() -> List[str]:
    """Fatal problems: the Hermes surface we build on has moved."""
    problems: List[str] = []

    try:
        from gateway.config import Platform

        if not hasattr(Platform, "WHATSAPP"):
            problems.append("gateway.config.Platform has no WHATSAPP member")
    except Exception as exc:
        problems.append(f"cannot import gateway.config.Platform ({exc})")

    try:
        from gateway.platforms.base import MessageEvent, MessageType

        missing = [a for a in _EVENT_ATTRS if not _has_field(MessageEvent, a)]
        if missing:
            problems.append(f"MessageEvent is missing {', '.join(missing)}")
        if not _has_field(MessageType, "TEXT"):
            problems.append("MessageType has no TEXT member")
    except Exception as exc:
        problems.append(f"cannot import gateway.platforms.base ({exc})")

    try:
        from gateway.session import SessionSource

        missing = [a for a in _SOURCE_ATTRS if not _has_field(SessionSource, a)]
        if missing:
            problems.append(f"SessionSource is missing {', '.join(missing)}")
    except Exception as exc:
        problems.append(f"cannot import gateway.session.SessionSource ({exc})")

    return problems


def check_context(ctx) -> List[str]:
    """Fatal problems: the plugin host cannot register what we need."""
    problems: List[str] = []
    for name in ("register_hook", "register_command"):
        if not callable(getattr(ctx, name, None)):
            problems.append(f"plugin context has no callable {name}()")
    return problems


def check_config(cfg) -> List[str]:
    """Warnings: the plugin will load, but will not do everything."""
    warnings: List[str] = []

    if not cfg.admins:
        warnings.append(
            "group_control.admins is empty, so nobody can run /gc and every chat "
            "stays on its default mode"
        )
    if not cfg.llm_base_url or not cfg.llm_api_key:
        warnings.append(
            "group_control.llm is not configured, so messages are archived but "
            "the bot will never reply"
        )
    if not cfg.knowledge_dir.is_dir():
        warnings.append(
            f"knowledge folder {cfg.knowledge_dir} does not exist, so replies "
            f"will have no business information to answer from"
        )
    elif not any(cfg.knowledge_dir.glob("*.md")):
        warnings.append(
            f"knowledge folder {cfg.knowledge_dir} has no .md files, so replies "
            f"will have no business information to answer from"
        )
    return warnings


def run(ctx, cfg) -> Tuple[List[str], List[str]]:
    """(fatal, warnings). Caller raises on fatal."""
    fatal = check_api() + check_context(ctx)
    warnings: List[str] = []
    try:
        warnings = check_config(cfg)
    except Exception as exc:
        warnings = [f"could not check configuration ({exc})"]

    for warning in warnings:
        logger.warning("group-control: %s", warning)
    for problem in fatal:
        logger.error("group-control: %s", problem)

    return fatal, warnings
