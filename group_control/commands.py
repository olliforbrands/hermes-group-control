"""Slash command: /gc mode observe|mention|support

Only numbers listed in group_control.admins may run this, in groups and DMs
alike. An empty admin list means nobody can change anything — anyone else's
/gc is ignored and treated as an ordinary message.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from .config import load_config
from .state import get_state
from .storage import MODES
from .whatsapp_ids import expand_whatsapp_identifiers, normalize_whatsapp_identifier

_USAGE = (
    "This chat:\n"
    "  /gc on            reply to every message\n"
    "  /gc off           record only, never reply\n"
    "  /gc mode mention  reply only when tagged\n"
    "  /gc status        show this chat's mode\n"
    "  /gc doctor        check everything is wired up\n"
    "\n"
    "From your own chat with the bot:\n"
    "  /gc list          every chat and its mode\n"
    "  /gc on 9199990000    turn one chat on\n"
    "  /gc off Retail Buyers   turn one chat off\n"
    "  /gc note 9199990000 wants bulk pricing"
)

_ALIASES = {"on": "support", "off": "observe"}


def _digits(value: str) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def match_chats(chats: list[dict], query: str) -> list[dict]:
    """Find chats by phone digits or by a piece of the name. Pure function."""
    query = str(query or "").strip()
    if not query:
        return []

    wanted_digits = _digits(query)
    if wanted_digits:
        hits = [c for c in chats if wanted_digits in _digits(c.get("jid", ""))]
        if hits:
            return hits

    lowered = query.lower()
    return [
        c
        for c in chats
        if lowered in str(c.get("name") or "").lower()
        or lowered in str(c.get("customer_name") or "").lower()
    ]


def format_chat_list(chats: list[dict]) -> str:
    """Metadata only — never message bodies. See storage.list_chats."""
    if not chats:
        return "No chats recorded yet."

    lines = [f"Chats ({len(chats)})", ""]
    for chat in chats:
        if chat.get("chat_type") == "group":
            label = str(chat.get("name") or chat.get("jid"))
        else:
            label = str(
                chat.get("customer_name") or chat.get("phone") or chat.get("jid")
            )
        lines.append(
            f"• {label} — {chat.get('chat_type')} — {chat.get('mode')} "
            f"— {chat.get('message_count', 0)} msgs"
        )
    lines.append("")
    lines.append("Change one: /gc on <number or name>")
    return "\n".join(lines)


def is_admin(user_id: str, admins: set[str]) -> bool:
    """True only if user_id is listed in admins. Empty list allows nobody."""
    if not admins:
        return False
    if not str(user_id or "").strip():
        return False

    user_aliases = expand_whatsapp_identifiers(user_id)
    if not user_aliases:
        user_aliases = {normalize_whatsapp_identifier(user_id)}

    for admin in admins:
        admin_aliases = expand_whatsapp_identifiers(admin)
        if not admin_aliases:
            admin_aliases = {normalize_whatsapp_identifier(admin)}
        if user_aliases & admin_aliases:
            return True

    return False


def _session_chat_id() -> str:
    try:
        from gateway.session_context import get_session_env

        return str(get_session_env("HERMES_SESSION_CHAT_ID", "") or "").strip()
    except Exception:
        return ""


def _session_user_id() -> str:
    try:
        from gateway.session_context import get_session_env

        return str(get_session_env("HERMES_SESSION_USER_ID", "") or "").strip()
    except Exception:
        return ""


def _session_platform() -> str:
    try:
        from gateway.session_context import get_session_env

        return str(get_session_env("HERMES_SESSION_PLATFORM", "") or "").strip().lower()
    except Exception:
        return ""


def _platform_value(platform: str) -> str:
    p = str(platform or "").strip().lower()
    if "." in p:
        return p.split(".")[-1]
    return p


def _mode_confirmation(mode: str, *, already: bool = False) -> str:
    prefix = "Already in" if already else "Switched to"
    if mode == "observe":
        return f"{prefix} observe — recording only, no replies."
    if mode == "mention":
        return f"{prefix} mention — replies only when tagged."
    return f"{prefix} support — replying to every message."


_CROSS_CHAT_IN_GROUP = (
    "Not here. Managing other chats only works in your own chat with the bot — "
    "otherwise this list would be posted into the group."
)


def format_doctor(cfg, chats: list[dict], warnings: list[str], this_mode: str) -> str:
    """Health report. Reaching you at all is itself the important signal:
    it means the plugin still owns WhatsApp dispatch."""
    knowledge = (
        len(list(cfg.knowledge_dir.glob("*.md"))) if cfg.knowledge_dir.is_dir() else 0
    )
    replying = sum(1 for c in chats if c.get("mode") in ("support", "mention"))

    lines = [
        "group-control is handling WhatsApp.",
        "",
        f"Hook: firing (this reply proves it)",
        f"Replies: {'on' if cfg.llm_base_url and cfg.llm_api_key else 'OFF — no llm configured'}",
        f"Model: {cfg.llm_model}",
        f"Knowledge files: {knowledge}",
        f"Admins: {len(cfg.admins)}",
        f"Chats: {len(chats)} ({replying} answering)",
        f"This chat: {this_mode}",
        f"Window: {cfg.history_limit} messages, ceiling {cfg.context_budget_tokens:,} tokens",
    ]
    if warnings:
        lines.append("")
        lines.extend(f"! {w}" for w in warnings)
    return "\n".join(lines)


def _doctor(cfg, store, chat_jid: str) -> str:
    from .preflight import check_config

    return format_doctor(
        cfg,
        store.list_chats(),
        check_config(cfg),
        store.get_chat_mode(chat_jid) or "observe",
    )


def _label(chat: dict) -> str:
    if chat.get("chat_type") == "group":
        return str(chat.get("name") or chat.get("jid"))
    return str(chat.get("customer_name") or chat.get("phone") or chat.get("jid"))


def _resolve_target(store, query: str, in_group: bool):
    """Returns (jid, label, error)."""
    if in_group:
        return None, None, _CROSS_CHAT_IN_GROUP

    hits = match_chats(store.list_chats(), query)
    if not hits:
        return None, None, f"No chat matches '{query}'. Try /gc list."
    if len(hits) > 1:
        names = ", ".join(_label(c) for c in hits[:6])
        return None, None, f"'{query}' matches {len(hits)} chats: {names}. Be more specific."
    return str(hits[0]["jid"]), _label(hits[0]), None


def _set_mode(store, jid: str, label: Optional[str], mode: str) -> str:
    where = f" for {label}" if label else ""
    if store.get_chat_mode(jid) == mode:
        return _mode_confirmation(mode, already=True) + where
    now = datetime.now(timezone.utc).isoformat()
    if not store.set_chat_mode(jid, mode, now):
        return (
            "That chat is not in the archive yet. It needs one message first."
        )
    return _mode_confirmation(mode, already=False) + where


def handle_gc_command_for_source(
    raw_args: str,
    user_id: str,
    chat_id: str,
    platform: str,
) -> Optional[str]:
    """Run /gc for one message source.

    Returns the text to send back, or None when the sender is not an admin —
    the caller then treats the message as ordinary text.
    """
    cfg = load_config()
    if not is_admin(user_id, cfg.admins):
        return None

    plat = _platform_value(platform)
    if plat and plat != "whatsapp":
        return "Run this command from a WhatsApp chat."

    chat_jid = str(chat_id or "").strip()
    if not chat_jid:
        return "Run this command inside a WhatsApp chat."

    argv = (raw_args or "").strip().split()
    if not argv:
        return _USAGE

    _, store = get_state()
    in_group = chat_jid.endswith("@g.us")
    cmd = argv[0].lower()
    rest = argv[1:]

    if cmd == "status":
        return f"This chat is in {store.get_chat_mode(chat_jid) or 'observe'} mode."

    if cmd == "doctor":
        return _doctor(cfg, store, chat_jid)

    if cmd == "list":
        if in_group:
            return _CROSS_CHAT_IN_GROUP
        return format_chat_list(store.list_chats())

    if cmd == "note":
        if not rest:
            return "Usage: /gc note <text>   or   /gc note <number or name> <text>"
        target_jid, label = chat_jid, None
        if not in_group and len(rest) > 1 and _digits(rest[0]):
            found, found_label, _err = _resolve_target(store, rest[0], in_group)
            if found:
                target_jid, label, rest = found, found_label, rest[1:]
        if not store.set_notes(target_jid, " ".join(rest)):
            return "That chat is not in the archive yet."
        return f"Note saved{f' for {label}' if label else ''}."

    if cmd in _ALIASES or cmd == "mode":
        if cmd == "mode":
            if not rest:
                return "Mode must be `observe`, `mention` or `support`."
            mode, rest = rest[0].lower(), rest[1:]
        else:
            mode = _ALIASES[cmd]
        if mode not in MODES:
            return "Mode must be `observe`, `mention` or `support`."

        if not rest:
            return _set_mode(store, chat_jid, None, mode)

        target_jid, label, error = _resolve_target(store, " ".join(rest), in_group)
        if error:
            return error
        return _set_mode(store, target_jid, label, mode)

    return _USAGE


def handle_gc_command(raw_args: str) -> Optional[str]:
    """Slash-command entry (session env when gateway has set context)."""
    return handle_gc_command_for_source(
        raw_args,
        user_id=_session_user_id(),
        chat_id=_session_chat_id(),
        platform=_session_platform(),
    )
