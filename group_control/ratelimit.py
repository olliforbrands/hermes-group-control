"""Basic outbound throttle.

Deliberately simple: a rolling count of replies per chat and overall. It exists
to stop a malfunction machine-gunning messages from your number, which is how
numbers get banned. Extend it (per-hour caps, backoff, quiet hours) on top.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict, deque
from typing import Deque, Dict

logger = logging.getLogger(__name__)


class RateLimiter:
    """Rolling-window caps. In-memory, so it resets on restart.

    ponytail: in-memory counters. Move to the DB only if you need caps to
    survive a gateway restart.
    """

    def __init__(self, per_chat: int, overall: int, window_s: int = 60) -> None:
        self.per_chat = max(1, per_chat)
        self.overall = max(1, overall)
        self.window_s = max(1, window_s)
        self._chat: Dict[str, Deque[float]] = defaultdict(deque)
        self._all: Deque[float] = deque()
        self._lock = threading.Lock()

    def _trim(self, series: Deque[float], now: float) -> None:
        cutoff = now - self.window_s
        while series and series[0] < cutoff:
            series.popleft()

    def allow(self, chat_id: str) -> bool:
        """True if we may send now. Records the send when it returns True."""
        now = time.monotonic()
        with self._lock:
            chat_series = self._chat[chat_id]
            self._trim(chat_series, now)
            self._trim(self._all, now)

            if len(chat_series) >= self.per_chat:
                logger.warning(
                    "group-control: chat reply cap hit (%d in %ds), staying quiet",
                    self.per_chat,
                    self.window_s,
                )
                return False
            if len(self._all) >= self.overall:
                logger.warning(
                    "group-control: global reply cap hit (%d in %ds), staying quiet",
                    self.overall,
                    self.window_s,
                )
                return False

            chat_series.append(now)
            self._all.append(now)
            return True
