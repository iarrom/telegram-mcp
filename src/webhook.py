"""Optional delivery of incoming Telegram messages to another agent."""

from __future__ import annotations

import asyncio
import json
import logging
import urllib.error
import urllib.request
from collections import OrderedDict

logger = logging.getLogger(__name__)


class Webhook:
    def __init__(self, url: str | None, secret: str | None) -> None:
        self.url = url
        self.secret = secret
        self._seen: OrderedDict[tuple[int, int], None] = OrderedDict()

    def accept(self, chat_id: int, message_id: int) -> bool:
        key = (chat_id, message_id)
        if key in self._seen:
            return False
        self._seen[key] = None
        while len(self._seen) > 1000:
            self._seen.popitem(last=False)
        return True

    def dispatch(self, payload: dict) -> None:
        if not self.url:
            return
        asyncio.create_task(self._post(payload))

    async def _post(self, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json", "User-Agent": "telegram-mcp"}
        if self.secret:
            headers["X-Webhook-Secret"] = self.secret
        request = urllib.request.Request(self.url or "", data=body, headers=headers, method="POST")

        def send() -> None:
            with urllib.request.urlopen(request, timeout=10) as response:
                response.read()

        try:
            await asyncio.to_thread(send)
        except (urllib.error.URLError, TimeoutError, OSError):
            logger.warning("webhook delivery failed", exc_info=True)
