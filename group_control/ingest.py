"""Ingest WhatsApp messages (groups and DMs) into the archive."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Tuple

from gateway.config import Platform
from gateway.platforms.base import MessageEvent, MessageType

from .media import copy_media_files
from .state import get_state
from .whatsapp_ids import expand_whatsapp_identifiers

logger = logging.getLogger(__name__)


def is_whatsapp_message(event) -> bool:
    """True for any real inbound WhatsApp message — group or DM."""
    if getattr(event, "internal", False):
        return False
    source = getattr(event, "source", None)
    if source is None:
        return False
    platform = getattr(source, "platform", None)
    plat_val = getattr(platform, "value", platform)
    if str(plat_val) != Platform.WHATSAPP.value:
        return False
    return bool(getattr(source, "chat_id", ""))


def chat_type_of(source) -> str:
    """'group' or 'dm'. Trusts the envelope, falls back to the JID suffix."""
    declared = str(getattr(source, "chat_type", "") or "").strip().lower()
    if declared == "group":
        return "group"
    if declared in {"dm", "private", "direct", "individual"}:
        return "dm"
    return "group" if str(getattr(source, "chat_id", "")).endswith("@g.us") else "dm"


def _phone_of(jid: str) -> str:
    """The real phone number behind a chat id.

    WhatsApp increasingly delivers `…@lid` identifiers, whose digits are an
    internal id, not a number you can dial or match against the admin list.
    Resolve those through the bridge's mapping files.
    """
    jid = str(jid or "")
    if jid.endswith("@g.us"):
        return ""  # a group id is all digits, but it is not a number to dial

    local = jid.split("@", 1)[0].split(":", 1)[0]

    if jid.endswith("@lid"):
        for candidate in expand_whatsapp_identifiers(jid):
            if candidate != local and candidate.isdigit():
                return candidate
        return ""

    return local if local.isdigit() else ""


def ingest_message(event: MessageEvent) -> Tuple[str, str, bool]:
    """Archive message. Returns (mode, chat_type, ingest_ok)."""
    cfg, store = get_state()
    source = event.source
    chat_jid = str(source.chat_id or "")
    chat_type = chat_type_of(source)
    if not chat_jid:
        return cfg.default_mode(chat_type), chat_type, False

    now = datetime.now(timezone.utc).isoformat()
    name = str(source.chat_name or chat_jid)
    message_id = str(event.message_id or "")
    if not message_id:
        message_id = f"noid-{now}-{hash(event.text) & 0xFFFFFFFF:x}"

    default_mode = cfg.default_mode(chat_type)

    # Profile facts that arrive free with the envelope — no extra LLM tokens.
    customer_name = str(source.user_name or "") if chat_type == "dm" else ""
    phone = _phone_of(chat_jid) if chat_type == "dm" else ""

    if store.message_exists(message_id):
        mode = store.upsert_chat(
            chat_jid, name, chat_type, default_mode, now, customer_name, phone
        )
        return mode, chat_type, True

    mode = store.upsert_chat(
        chat_jid, name, chat_type, default_mode, now, customer_name, phone
    )

    msg_type = _msg_type_name(event)
    media_path = None
    mime_type = None
    media_size = None
    has_media = 0
    urls = list(getattr(event, "media_urls", None) or [])
    types = list(getattr(event, "media_types", None) or [])
    if urls:
        max_bytes = cfg.media_max_mb * 1024 * 1024
        media_path, mime_type, media_size = copy_media_files(
            urls, types, cfg.media_dir, chat_jid, message_id, max_bytes
        )
        if media_path:
            has_media = 1

    sender_jid = str(source.user_id or "")
    sender_name = str(source.user_name or "")

    try:
        store.insert_message(
            {
                "message_id": message_id,
                "group_jid": chat_jid,
                "sender_jid": sender_jid,
                "sender_name": sender_name,
                "body": str(event.text or ""),
                "ts": now,
                "msg_type": msg_type,
                "has_media": has_media,
                "media_path": media_path,
                "mime_type": mime_type,
                "media_size": media_size,
                "tokens_in": None,
                "tokens_out": None,
                "send_status": "",
            }
        )
        store.touch_chat(chat_jid, now)
        return mode, chat_type, True
    except Exception as exc:
        logger.exception("group-control: failed to insert message %s: %s", message_id, exc)
        return mode, chat_type, False


def _msg_type_name(event: MessageEvent) -> str:
    mt = getattr(event, "message_type", MessageType.TEXT)
    if mt == MessageType.PHOTO:
        return "photo"
    if mt == MessageType.VIDEO:
        return "video"
    if mt == MessageType.VOICE:
        return "voice"
    if mt == MessageType.DOCUMENT:
        return "document"
    return "text"
