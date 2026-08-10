"""Hermes group-control plugin — isolated per-chat WhatsApp assistant."""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def register(ctx) -> None:
    # Imported here, not at module scope: the gateway modules only exist inside
    # a Hermes runtime, and the isolation tests import group_control.* without one.
    from .commands import handle_gc_command
    from .config import load_config
    from .hook import on_pre_gateway_dispatch
    from .preflight import run as preflight

    fatal, _warnings = preflight(ctx, load_config())
    if fatal:
        # Refuse to load rather than run half-wired. A partly-working plugin
        # here means Hermes answers WhatsApp itself, out of shared memory.
        raise RuntimeError(
            "group-control: refusing to load — " + "; ".join(fatal)
        )

    ctx.register_hook("pre_gateway_dispatch", on_pre_gateway_dispatch)
    ctx.register_command(
        "gc",
        handler=handle_gc_command,
        description="Chat control: /gc mode observe|mention|support",
        args_hint="mode observe|mention|support",
    )
    logger.info("group-control: loaded, WhatsApp dispatch is owned by this plugin")
