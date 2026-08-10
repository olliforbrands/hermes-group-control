"""Business knowledge pack: every .md file in the knowledge folder.

Shared by every chat on purpose — it is the catalogue, prices and FAQ, the
same answers you would give any customer. Nothing customer-specific belongs
here; per-chat context comes from ChatStore.
"""

from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger(__name__)

_MAX_CHARS = 24000


def load_knowledge(directory: Path) -> str:
    if not directory or not directory.is_dir():
        return ""

    parts: list[str] = []
    for path in sorted(directory.glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError as exc:
            logger.warning("group-control: cannot read %s: %s", path, exc)
            continue
        if text:
            parts.append(f"## {path.stem}\n{text}")

    blob = "\n\n".join(parts)
    if len(blob) > _MAX_CHARS:
        # ponytail: flat truncation. Swap for retrieval only if a business
        # genuinely outgrows ~24k chars of notes.
        logger.warning(
            "group-control: knowledge pack is %d chars, truncating to %d",
            len(blob),
            _MAX_CHARS,
        )
        blob = blob[:_MAX_CHARS] + "\n\n[truncated]"
    return blob
