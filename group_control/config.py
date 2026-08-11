"""Load group_control settings from ~/.hermes/config.yaml and environment."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Set

from .storage import MODES

_DEFAULT_HOME = Path.home() / ".hermes" / "group-control"


@dataclass(frozen=True)
class GroupControlConfig:
    db_path: Path
    media_dir: Path
    knowledge_dir: Path
    media_max_mb: int
    default_mode_group: str
    default_mode_dm: str
    admins: Set[str]
    history_limit: int
    summary_batch: int
    context_budget_tokens: int
    reply_delay_s: float
    reply_max_wait_s: float
    max_replies_per_chat: int
    max_replies_overall: int
    max_reply_tokens: int
    reasoning_effort: str
    llm_base_url: str
    llm_api_key: str
    llm_model: str

    def default_mode(self, chat_type: str) -> str:
        return self.default_mode_dm if chat_type == "dm" else self.default_mode_group


def _expand_path(raw: str, default: Path) -> Path:
    if not raw:
        return default
    return Path(os.path.expanduser(str(raw).strip())).resolve()


def _parse_admins(raw) -> Set[str]:
    parts: list[str] = []
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.replace(",", " ").split() if p.strip()]
    elif isinstance(raw, list):
        parts = [str(p).strip() for p in raw if str(p).strip()]
    env_extra = os.getenv("GROUP_CONTROL_ADMINS", "").strip()
    if env_extra:
        parts.extend(p.strip() for p in env_extra.replace(",", " ").split() if p.strip())
    return set(parts)


def _hermes_env(name: str) -> str:
    """Read a key from ~/.hermes/.env.

    Hermes loads its .env into its own config object rather than os.environ,
    so the provider key is not visible to plugins any other way.
    """
    home = Path(os.getenv("HERMES_HOME", Path.home() / ".hermes"))
    env_file = home / ".env"
    try:
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            if key.strip() == name:
                return value.strip().strip("\"'")
    except OSError:
        pass
    return ""


def _mode(raw, fallback: str) -> str:
    value = str(raw or "").strip().lower()
    return value if value in MODES else fallback


def load_config() -> GroupControlConfig:
    section: dict = {}
    try:
        from hermes_cli.config import load_config as load_hermes_config

        cfg = load_hermes_config()
        if isinstance(cfg, dict):
            section = cfg.get("group_control") or {}
        else:
            section = getattr(cfg, "group_control", None) or {}
    except Exception:
        section = {}

    if not isinstance(section, dict):
        section = {}

    db_path = _expand_path(
        str(section.get("db_path") or os.getenv("GROUP_CONTROL_DB_PATH", "")),
        _DEFAULT_HOME / "data.db",
    )
    media_dir = _expand_path(
        str(section.get("media_dir") or os.getenv("GROUP_CONTROL_MEDIA_DIR", "")),
        _DEFAULT_HOME / "media",
    )
    knowledge_dir = _expand_path(
        str(section.get("knowledge_dir") or os.getenv("GROUP_CONTROL_KNOWLEDGE_DIR", "")),
        _DEFAULT_HOME / "business",
    )

    media_max_mb = int(
        section.get("media_max_mb") or os.getenv("GROUP_CONTROL_MEDIA_MAX_MB", "50") or 50
    )
    # 12 turns covers a normal WhatsApp exchange; the profile line carries what
    # matters from before that. Raise it only if replies start losing the thread.
    history_limit = int(
        section.get("history_limit") or os.getenv("GROUP_CONTROL_HISTORY_LIMIT", "20") or 20
    )
    # Older messages fold into the summary once this many pile up beyond the
    # verbatim window — one summarisation call per batch, not per message.
    summary_batch = int(
        section.get("summary_batch") or os.getenv("GROUP_CONTROL_SUMMARY_BATCH", "20") or 20
    )
    # Hard ceiling on the assembled prompt. Leaves room under a 128k model
    # window for the reply itself.
    context_budget_tokens = int(
        section.get("context_budget_tokens")
        or os.getenv("GROUP_CONTROL_CONTEXT_BUDGET", "90000")
        or 90000
    )

    # Wait for a quiet gap before answering, so a burst of short messages gets
    # one reply instead of three. Kept short: this is paid on EVERY reply, and
    # a follow-up arriving mid-generation cancels the pending answer anyway,
    # which extends the real coalescing window by the model's own latency.
    reply_delay_s = float(
        section.get("reply_delay_s") or os.getenv("GROUP_CONTROL_REPLY_DELAY", "1") or 1
    )
    # Never hold a reply longer than this, however fast they keep typing.
    reply_max_wait_s = float(
        section.get("reply_max_wait_s")
        or os.getenv("GROUP_CONTROL_REPLY_MAX_WAIT", "15")
        or 15
    )
    max_replies_per_chat = int(
        section.get("max_replies_per_chat")
        or os.getenv("GROUP_CONTROL_MAX_REPLIES_PER_CHAT", "6")
        or 6
    )
    max_replies_overall = int(
        section.get("max_replies_overall")
        or os.getenv("GROUP_CONTROL_MAX_REPLIES_OVERALL", "20")
        or 20
    )
    # Reasoning models burn hundreds of hidden tokens before answering. On a
    # support bot that is pure latency: measured 2.1s -> 0.7s with it off, and
    # the answers got BETTER, because the model stops talking itself out of a
    # simple lookup. Set to "" if your provider rejects the parameter.
    reasoning_effort = str(
        section.get("reasoning_effort")
        if section.get("reasoning_effort") is not None
        else os.getenv("GROUP_CONTROL_REASONING_EFFORT", "none")
    ).strip()

    # A WhatsApp reply should be a couple of sentences. Capping generation is
    # the other half of the latency fix — long answers are slow answers.
    max_reply_tokens = int(
        section.get("max_reply_tokens")
        or os.getenv("GROUP_CONTROL_MAX_REPLY_TOKENS", "200")
        or 200
    )

    # Groups stay silent unless switched on; DMs answer out of the box.
    legacy = section.get("default_mode")
    default_mode_group = _mode(section.get("default_mode_group") or legacy, "observe")
    default_mode_dm = _mode(section.get("default_mode_dm"), "support")

    llm = section.get("llm")
    if not isinstance(llm, dict):
        llm = {}

    return GroupControlConfig(
        db_path=db_path,
        media_dir=media_dir,
        knowledge_dir=knowledge_dir,
        media_max_mb=max(1, media_max_mb),
        default_mode_group=default_mode_group,
        default_mode_dm=default_mode_dm,
        admins=_parse_admins(section.get("admins")),
        history_limit=max(1, history_limit),
        summary_batch=max(1, summary_batch),
        context_budget_tokens=max(1000, context_budget_tokens),
        reply_delay_s=max(0.0, reply_delay_s),
        reply_max_wait_s=max(reply_delay_s, reply_max_wait_s),
        max_replies_per_chat=max(1, max_replies_per_chat),
        max_replies_overall=max(1, max_replies_overall),
        max_reply_tokens=max(32, max_reply_tokens),
        reasoning_effort=reasoning_effort,
        llm_base_url=str(
            llm.get("base_url") or os.getenv("GROUP_CONTROL_LLM_BASE_URL", "")
            or os.getenv("OPENAI_BASE_URL", "")
        ).strip().rstrip("/"),
        llm_api_key=str(
            llm.get("api_key")
            or os.getenv("GROUP_CONTROL_LLM_API_KEY", "")
            or os.getenv("OPENAI_API_KEY", "")
            # Reuse the key Hermes already holds rather than copying the
            # secret into a second place.
            or os.getenv("DEEPSEEK_API_KEY", "")
            or _hermes_env("DEEPSEEK_API_KEY")
            or _hermes_env("OPENAI_API_KEY")
        ).strip(),
        llm_model=str(
            llm.get("model") or os.getenv("GROUP_CONTROL_LLM_MODEL", "") or "gpt-4o-mini"
        ).strip(),
    )
