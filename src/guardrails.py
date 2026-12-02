"""Send limits and the Saved Messages kill switch."""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from pathlib import Path


class PausedError(Exception):
    """Sending is disabled until /start is written to Saved Messages."""


class RateLimitError(Exception):
    """The recent send window is full and the wait would be too long."""


class Guardrails:
    def __init__(
        self,
        per_minute: int,
        min_interval: float,
        *,
        max_wait: float = 20,
        state_path: Path | None = None,
    ) -> None:
        self.per_minute = per_minute
        self.min_interval = min_interval
        self.max_wait = max_wait
        self.state_path = state_path
        self.paused = False
        self.pause_reason = ""
        self._sent_at: deque[float] = deque()
        self._lock = asyncio.Lock()
        self._load()

    def pause(self, reason: str = "manual") -> None:
        self.paused = True
        self.pause_reason = reason
        self._save()

    def resume(self) -> None:
        self.paused = False
        self.pause_reason = ""
        self._save()

    async def before_send(self) -> None:
        """Reserve a send slot, waiting only for a short human-like gap."""
        async with self._lock:
            if self.paused:
                reason = self.pause_reason or "manual"
                raise PausedError(
                    "sending is paused "
                    f"({reason}). Send /start to Saved Messages to resume."
                )

            now = time.monotonic()
            while self._sent_at and now - self._sent_at[0] >= 60:
                self._sent_at.popleft()

            wait = 0.0
            if self._sent_at:
                since_last = now - self._sent_at[-1]
                if since_last < self.min_interval:
                    wait = self.min_interval - since_last
            if len(self._sent_at) >= self.per_minute:
                wait = max(wait, 60 - (now - self._sent_at[0]))
            if wait > self.max_wait:
                raise RateLimitError(
                    f"send limit is {self.per_minute} messages per minute; retry in {int(wait)} seconds"
                )
            self._sent_at.append(now + wait)
            if wait:
                await asyncio.sleep(wait)

    def _load(self) -> None:
        if self.state_path is None or not self.state_path.is_file():
            return
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        self.paused = bool(payload.get("paused"))
        self.pause_reason = str(payload.get("pause_reason") or "")

    def _save(self) -> None:
        if self.state_path is None:
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"paused": self.paused, "pause_reason": self.pause_reason}
        self.state_path.write_text(json.dumps(payload), encoding="utf-8")
