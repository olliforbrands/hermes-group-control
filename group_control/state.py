"""Process-wide config + storage handle.

Deliberately free of `gateway` imports so the isolation tests can run without
a Hermes checkout.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional, Tuple

from .config import GroupControlConfig, load_config
from .storage import ChatStore, Storage

logger = logging.getLogger(__name__)

_storage: Optional[Storage] = None
_config: Optional[GroupControlConfig] = None


def get_state() -> Tuple[GroupControlConfig, Storage]:
    global _storage, _config
    if _config is None:
        _config = load_config()
    if _storage is None:
        _storage = Storage(_config.db_path)
    return _config, _storage


def reset_state() -> None:
    """Drop cached config/storage. For tests and after a config reload."""
    global _storage, _config
    _storage = None
    _config = None


def get_chat_store(chat_id: str) -> ChatStore:
    """The only handle the reply path gets. Locked to one chat."""
    _, store = get_state()
    return ChatStore(store, chat_id)


def record_bot_reply(
    chat_id: str,
    text: str,
    tokens_in: int = 0,
    tokens_out: int = 0,
    send_status: str = "sent",
) -> None:
    """Store our own reply, with what it cost and whether it went out."""
    _, store = get_state()
    now = datetime.now(timezone.utc).isoformat()
    try:
        store.insert_message(
            {
                "message_id": f"bot-{chat_id}-{now}",
                "group_jid": str(chat_id),
                "sender_jid": "__bot__",
                "sender_name": "",
                "body": str(text),
                "ts": now,
                "msg_type": "text",
                "has_media": 0,
                "media_path": None,
                "mime_type": None,
                "media_size": None,
                "tokens_in": int(tokens_in),
                "tokens_out": int(tokens_out),
                "send_status": send_status,
            }
        )
    except Exception as exc:
        logger.warning("group-control: failed to record bot reply: %s", exc)
