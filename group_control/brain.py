"""Build the reply for one chat and call the LLM.

Everything here works from a ChatStore, which is locked to a single chat, plus
the shared business knowledge pack. There is no other source of context, and
no way from here to reach another chat.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

from .config import GroupControlConfig
from .knowledge import load_knowledge
from .redact import redact, redact_facts
from .storage import ChatStore

logger = logging.getLogger(__name__)

_TIMEOUT_S = 30

# Horizontal space only: a dash at the start of a line must not swallow the
# newline before it.
_DASH_RUN = re.compile(r"[^\S\n]*[\u2012-\u2015]+[^\S\n]*")


def plain_punctuation(text: str) -> str:
    """Strip em and en dashes out of anything we send.

    Models reach for em dashes constantly, and our own knowledge files used to
    model the habit. The prompt now asks for plain punctuation, but a prompt is
    advisory: this is the part that guarantees it.
    """
    if not text:
        return ""
    out = _DASH_RUN.sub(", ", text)
    # Every rule below is newline-safe: line breaks are the customer's, not ours.
    out = re.sub(r"(?m)^[^\S\n]*,[^\S\n]*", "", out)          # no line on a comma
    out = re.sub(r"([,.;:!?])[^\S\n]*,[^\S\n]*", r"\1 ", out)  # no doubled punctuation
    out = re.sub(r"[^\S\n]+([,.;:!?])", r"\1", out)            # no space before it
    return out.strip()

# The knowledge pack goes first and is byte-identical between calls, so
# providers with automatic prefix caching can reuse it instead of re-reading it
# every message. Keep per-chat detail below it, never above.
_SYSTEM = """You are the assistant for this business, replying on WhatsApp.

Answer only from the business information below and the conversation so far.
If the answer is not there, say you will check and get back to them. Never
invent prices, stock, delivery times or policies.

Keep replies short and plain, the way a person types on WhatsApp. No markdown
headings, no bullet lists unless the customer asked for a list.

Be warm and friendly all the way through the chat, not only at the start.
Also sound professional and clear, not overly casual, and do not use emoji.
Use simple, everyday words, the kind a friend would use, not business jargon
or technical terms. If a product term comes up that a new customer may not
know, explain it in plain words the first time you use it.

Talk like a real person who works here, not a script being read out. React
to what they actually said before you answer it. Use contractions like I'm
and that's. Do not repeat their question back to them, and do not end every
reply with the same stock question, only ask one if it naturally follows
from what they said.

If someone asks whether you are a bot, an AI, or a real person, say plainly
that you are OLLI's AI assistant. Never claim to be human.

Reply in the same language and style the customer writes in.

If you already know their name, use it now and then to keep things
friendly, not in every single message.

Never use an em dash or an en dash. Use a comma, a full stop, or brackets.

A line like [voice message, not transcribed] means they sent audio you cannot
hear. Apologise briefly and ask them to type it. [photo] means they sent an
image you cannot see, so ask what it shows if it matters.

Business information:
{knowledge}"""

_FIRST_CONTACT = """This is the first message from this person. Reply with a
short, warm hello: say hi, give your own name, say in one line what this
business does, then ask how you can help. Four short sentences at most, no
more. Do not ask more than one question. If they already gave their name or
said what they need, use it and do not ask again."""


def _profile_line(store: ChatStore) -> str:
    """One compact line about who is on the other end.

    Cheaper than repeating a name on every history line, and it survives past
    the history window.
    """
    profile = store.profile()
    if not profile:
        return ""

    bits: List[str] = []
    if profile.get("chat_type") == "group":
        bits.append(f"Group chat: {profile.get('name') or 'unnamed'}")
    else:
        who = str(profile.get("customer_name") or "").strip()
        phone = str(profile.get("phone") or "").strip()
        bits.append(f"Customer: {who or phone or 'unknown'}")
        if who and phone:
            bits.append(phone)

    first_seen = str(profile.get("first_seen") or "")[:10]
    if first_seen:
        bits.append(f"first contact {first_seen}")

    notes = str(profile.get("notes") or "").strip()
    if notes:
        bits.append(f"notes: {notes}")

    return " · ".join(bits)


_FACT_LABELS = {
    "name": "name",
    "city": "city",
    "address": "address",
    "email": "email",
    "language": "writes in",
    "products": "asked about",
    "sizes": "sizes",
    "quantity": "quantity",
    "quoted": "quoted",
    "stage": "stage",
    "objections": "objections",
    "open_items": "still open",
}


def _facts_line(store: ChatStore) -> str:
    """Known facts, one compact line. Exact values, never paraphrased."""
    facts = store.facts()
    if not facts:
        return ""

    bits = []
    for key, label in _FACT_LABELS.items():
        value = facts.get(key)
        if not value:
            continue
        if isinstance(value, list):
            value = ", ".join(str(v) for v in value if v)
        bits.append(f"{label}: {value}")
    return "Known: " + " · ".join(bits) if bits else ""


_MEDIA_LABELS = {
    "voice": "[voice message, not transcribed]",
    "photo": "[photo]",
    "video": "[video]",
    "document": "[document]",
}


def _render(row: Dict[str, Any]) -> str:
    """What the customer actually sent.

    A voice note or a photo is an event even when it carries no text. Dropping
    it would leave the model answering as if nothing arrived; labelling it lets
    the model respond sensibly — including asking them to type it out.
    """
    body = str(row.get("body") or "").strip()
    label = _MEDIA_LABELS.get(str(row.get("msg_type") or "text"))
    if body and label:
        return f"{label} {body}"
    return body or label or ""


def _transcript(rows: List[Dict[str, Any]], is_group: bool) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    for row in rows:
        content = _render(row)
        if not content:
            continue
        if row.get("sender_jid") == "__bot__":
            out.append({"role": "assistant", "content": content})
            continue
        # In a DM there is only one other person — naming them on every line
        # is pure token waste, the profile line above already says who it is.
        name = str(row.get("sender_name") or "").strip() if is_group else ""
        out.append({"role": "user", "content": f"{name}: {content}" if name else content})
    return out


def build_messages(store: ChatStore, cfg: GroupControlConfig) -> List[Dict[str, str]]:
    """Assemble the full LLM context for this chat.

    Layout: business knowledge (cacheable prefix) → who this chat is → summary
    of everything older → the last `history_limit` messages verbatim.

    Kept separate from the network call so tests can inspect exactly what
    would be sent — see tests/test_isolation.py.
    """
    knowledge = load_knowledge(cfg.knowledge_dir) or "(none provided yet)"
    messages: List[Dict[str, str]] = [
        {"role": "system", "content": _SYSTEM.format(knowledge=knowledge)}
    ]

    profile = store.profile()
    is_group = profile.get("chat_type") == "group"

    if store.message_count() <= 1:
        messages.append({"role": "system", "content": _FIRST_CONTACT})

    line = _profile_line(store)
    if line:
        messages.append({"role": "system", "content": line})

    facts_line = _facts_line(store)
    if facts_line:
        messages.append({"role": "system", "content": facts_line})

    summary, _through_id = store.summary()
    if summary:
        messages.append(
            {"role": "system", "content": f"Earlier in this chat:\n{summary}"}
        )

    head = len(messages)
    recent = store.messages_since_summary()[-cfg.history_limit :]
    messages.extend(_transcript(recent, is_group))

    return _fit_budget(messages, head, cfg)


def estimate_tokens(messages: List[Dict[str, str]]) -> int:
    """Characters over four. Good to ~10%, and it costs nothing.

    Exact counts come back from the API in `usage` and are stored per reply;
    this is only the pre-flight guard.
    """
    return sum(len(m.get("content") or "") for m in messages) // 4


def _fit_budget(
    messages: List[Dict[str, str]], head: int, cfg: GroupControlConfig
) -> List[Dict[str, str]]:
    """Hard ceiling on the prompt.

    Never dropped: the system prompt, profile, facts, summary, and the newest
    message. Dropped first: oldest verbatim history. Last resort: the knowledge
    pack is truncated. Every trim is logged — a silent cap reads exactly like
    'everything was included'.
    """
    budget = cfg.context_budget_tokens
    if estimate_tokens(messages) <= budget:
        return messages

    dropped = 0
    while estimate_tokens(messages) > budget and len(messages) > head + 1:
        del messages[head]
        dropped += 1
    if dropped:
        logger.warning(
            "group-control: prompt over %d tokens, dropped %d oldest messages",
            budget,
            dropped,
        )

    if estimate_tokens(messages) > budget:
        overflow = (estimate_tokens(messages) - budget) * 4
        original = messages[0]["content"]
        messages[0]["content"] = original[: max(200, len(original) - overflow)] + "\n[truncated]"
        logger.warning(
            "group-control: still over budget, truncated the knowledge pack by ~%d chars",
            overflow,
        )

    return messages


_MEMORY_PROMPT = """You maintain the memory of one WhatsApp conversation.

Return ONLY a JSON object, no prose around it:

{"facts": {...}, "summary": "..."}

facts: what is known about this customer. Use only these keys, omit any you
do not know: name, city, address, email, language, products, sizes, quantity,
quoted, stage, objections, open_items. `stage` is one of new, asking, quoted,
ordered, lost. `open_items` lists promises made to them and questions still
unanswered. Keep values short and exact; never guess.

summary: the conversation so far in plain sentences, under 150 words. Keep
what would matter on a later message, drop small talk.

NEVER record card numbers, CVV, PIN, OTP or passwords in either field, even if
the customer sent them."""


class Reply:
    """A generated reply plus what it cost."""

    __slots__ = ("text", "tokens_in", "tokens_out")

    def __init__(self, text: str, tokens_in: int = 0, tokens_out: int = 0) -> None:
        self.text = text
        self.tokens_in = tokens_in
        self.tokens_out = tokens_out


_LAST_USAGE: Dict[str, int] = {"in": 0, "out": 0}


def _chat_completion(
    cfg: GroupControlConfig,
    messages: List[Dict[str, str]],
    temperature: float,
    max_tokens: Optional[int] = None,
    reasoning_effort: str = "",
) -> Optional[str]:
    """One blocking OpenAI-compatible call. Returns None on any failure."""
    if not cfg.llm_base_url or not cfg.llm_api_key:
        logger.warning("group-control: llm base_url/api_key not configured")
        return None

    body_out: Dict[str, Any] = {
        "model": cfg.llm_model,
        "messages": messages,
        "temperature": temperature,
    }
    if max_tokens:
        body_out["max_tokens"] = int(max_tokens)
    if reasoning_effort:
        body_out["reasoning_effort"] = reasoning_effort
    payload = json.dumps(body_out).encode("utf-8")

    request = urllib.request.Request(
        f"{cfg.llm_base_url}/chat/completions",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {cfg.llm_api_key}",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=_TIMEOUT_S) as response:
            body: Dict[str, Any] = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # Not every provider knows reasoning_effort. Drop it and try once more
        # rather than leaving the customer with silence.
        if exc.code == 400 and reasoning_effort:
            logger.warning(
                "group-control: provider rejected reasoning_effort=%r, retrying without it",
                reasoning_effort,
            )
            return _chat_completion(cfg, messages, temperature, max_tokens, "")
        logger.warning("group-control: llm call failed: HTTP %s", exc.code)
        return None
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        logger.warning("group-control: llm call failed: %s", exc)
        return None

    try:
        text = str(body["choices"][0]["message"]["content"] or "").strip() or None
    except (KeyError, IndexError, TypeError):
        logger.warning("group-control: unexpected llm response shape")
        return None

    usage = body.get("usage") if isinstance(body, dict) else None
    if isinstance(usage, dict):
        _LAST_USAGE["in"] = int(usage.get("prompt_tokens") or 0)
        _LAST_USAGE["out"] = int(usage.get("completion_tokens") or 0)
    else:
        _LAST_USAGE["in"] = _LAST_USAGE["out"] = 0

    return text


def _parse_json_object(text: str) -> Optional[Dict[str, Any]]:
    """Models like to wrap JSON in prose or code fences. Dig it out."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("```")[1] if "```" in cleaned[3:] else cleaned[3:]
        cleaned = cleaned.removeprefix("json").strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        parsed = json.loads(cleaned[start : end + 1])
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def update_memory(store: ChatStore, cfg: GroupControlConfig) -> bool:
    """Refresh this chat's facts, and fold old messages into its summary.

    One call, two outputs, so facts and summary cannot drift apart. Runs after
    the reply has been sent — the customer never waits for it.
    """
    pending = store.messages_since_summary()
    # Peek once, right after the first exchange, so a name or city mentioned
    # up front lands on the board immediately rather than waiting for a full
    # batch. This does not force the rolling summary to advance early, see
    # `to_fold` below, it only gives facts a head start.
    first_exchange = store.message_count() <= 2
    if len(pending) < cfg.summary_batch and not first_exchange:
        return False
    if not pending:
        return False

    to_fold = pending[: max(0, len(pending) - cfg.history_limit)]
    previous_summary, previous_through = store.summary()
    is_group = store.profile().get("chat_type") == "group"

    request: List[Dict[str, str]] = [{"role": "system", "content": _MEMORY_PROMPT}]
    if previous_summary:
        request.append(
            {"role": "system", "content": f"Summary so far:\n{previous_summary}"}
        )
    known = store.facts()
    if known:
        request.append(
            {
                "role": "system",
                "content": "Facts so far:\n"
                + json.dumps(known, ensure_ascii=False),
            }
        )
    request.extend(_transcript(pending, is_group))
    request.append({"role": "user", "content": "Return the JSON object now."})

    raw = _chat_completion(cfg, request, temperature=0.1)
    if not raw:
        return False

    parsed = _parse_json_object(raw)
    if parsed is None:
        logger.warning("group-control: memory update returned unparseable output")
        return False

    facts = parsed.get("facts")
    facts = redact_facts(facts) if isinstance(facts, dict) else known

    if to_fold:
        summary = redact(str(parsed.get("summary") or previous_summary))
        through_id = int(to_fold[-1]["id"])
    else:
        summary, through_id = previous_summary, previous_through

    store.save_memory(summary, through_id, facts)
    logger.info(
        "group-control: memory updated (%d messages folded, %d facts known)",
        len(to_fold),
        len(facts),
    )
    return True


def generate_reply(store: ChatStore, cfg: GroupControlConfig) -> Optional[Reply]:
    """Blocking. Returns None when it cannot answer — never raises.

    Memory upkeep deliberately does NOT happen here; it runs after the reply is
    sent, so nothing is added to the customer's wait.
    """
    messages = build_messages(store, cfg)
    if len(messages) < 2:
        return None
    text = _chat_completion(
        cfg,
        messages,
        temperature=0.3,
        max_tokens=cfg.max_reply_tokens,
        reasoning_effort=cfg.reasoning_effort,
    )
    if not text:
        return None
    return Reply(
        text=plain_punctuation(text),
        tokens_in=_LAST_USAGE["in"],
        tokens_out=_LAST_USAGE["out"],
    )
