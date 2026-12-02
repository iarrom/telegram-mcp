"""Long-lived Telethon client."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.tl.types import Channel, Chat, User

from src.guardrails import Guardrails
from src.webhook import Webhook

logger = logging.getLogger(__name__)

SAVED_ALIASES = {"me", "self", "saved", "saved messages", "избранное"}


class TelegramNotConnected(Exception):
    """The MTProto client has not finished connecting."""


class TelegramService:
    def __init__(
        self,
        *,
        api_id: int,
        api_hash: str,
        session_string: str,
        guard: Guardrails,
        webhook: Webhook,
        max_upload_bytes: int = 20 * 1024 * 1024,
    ) -> None:
        self.guard = guard
        self.webhook = webhook
        self.max_upload_bytes = max_upload_bytes
        self.me: User | None = None
        self._stopping = False
        self._runner: asyncio.Task[None] | None = None
        self._handlers_ready = False
        self.client = TelegramClient(
            StringSession(session_string),
            api_id,
            api_hash,
            connection_retries=5,
            retry_delay=2,
            auto_reconnect=True,
        )

    @property
    def is_connected(self) -> bool:
        return self.client.is_connected() and self.me is not None

    async def start(self) -> None:
        self._stopping = False
        self._runner = asyncio.create_task(self._run(), name="telegram-connection")

    async def stop(self) -> None:
        self._stopping = True
        if self.client.is_connected():
            await self.client.disconnect()
        if self._runner is not None:
            self._runner.cancel()
            try:
                await self._runner
            except asyncio.CancelledError:
                pass

    async def ensure_connected(self) -> None:
        if not self.is_connected:
            raise TelegramNotConnected("Telegram is still connecting. Retry in a few seconds.")

    async def resolve_chat(self, chat: str) -> Any:
        await self.ensure_connected()
        query = chat.strip()
        if not query:
            raise LookupError("chat is required")
        if query.casefold() in SAVED_ALIASES:
            return await self.client.get_entity("me")

        lookup = query[1:] if query.startswith("@") else query
        if lookup.lstrip("-").isdigit():
            return await self.client.get_entity(int(lookup))

        try:
            return await self.client.get_entity(lookup)
        except (ValueError, TypeError):
            pass
        except Exception as exc:
            logger.debug("direct entity lookup failed for %s: %s", lookup, exc)

        exact: Any = None
        partial: Any = None
        folded = lookup.casefold()
        async for dialog in self.client.iter_dialogs(limit=300):
            title = (dialog.name or "").casefold()
            username = (getattr(dialog.entity, "username", None) or "").casefold()
            if folded in {title, username}:
                exact = dialog.entity
                break
            if partial is None and folded in title:
                partial = dialog.entity
        found = exact or partial
        if found is None:
            raise LookupError(f"chat not found: {chat}")
        return found

    def describe_entity(self, entity: Any) -> dict[str, Any]:
        username = getattr(entity, "username", None)
        if isinstance(entity, User):
            title = " ".join(part for part in (entity.first_name, entity.last_name) if part) or username
            kind = "private"
        elif isinstance(entity, Channel):
            title = entity.title
            kind = "group" if entity.megagroup else "channel"
        elif isinstance(entity, Chat):
            title = entity.title
            kind = "group"
        else:
            title = getattr(entity, "title", None) or username or str(getattr(entity, "id", ""))
            kind = "chat"
        return {
            "id": getattr(entity, "id", None),
            "title": title,
            "username": username,
            "kind": kind,
        }

    async def _run(self) -> None:
        delay = 1
        while not self._stopping:
            try:
                await self.client.connect()
                if not await self.client.is_user_authorized():
                    logger.error("TG_SESSION_STRING is not authorized. Generate a new session locally.")
                    await self.client.disconnect()
                    await asyncio.sleep(60)
                    continue
                self.me = await self.client.get_me()
                self._install_handlers()
                logger.info("Telegram connected as id=%s", self.me.id)
                delay = 1
                await self.client.run_until_disconnected()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Telegram connection failed")
            if self._stopping:
                break
            logger.info("reconnecting to Telegram in %s seconds", delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)

    def _install_handlers(self) -> None:
        if self._handlers_ready:
            return
        self.client.add_event_handler(self._on_outgoing, events.NewMessage(outgoing=True))
        self.client.add_event_handler(self._on_incoming, events.NewMessage(incoming=True))
        self._handlers_ready = True

    async def _on_outgoing(self, event: events.NewMessage.Event) -> None:
        if self.me is None or not event.is_private or event.chat_id != self.me.id:
            return
        command = (event.raw_text or "").strip().casefold()
        if command == "/stop":
            self.guard.pause("manual")
            reply = "Пауза. Напиши /start в Избранное, чтобы снова разрешить отправку."
        elif command == "/start":
            self.guard.resume()
            reply = "Снова работаю."
        else:
            return
        try:
            await event.reply(reply)
        except Exception:
            logger.warning("could not confirm the pause toggle", exc_info=True)

    async def _on_incoming(self, event: events.NewMessage.Event) -> None:
        message = event.message
        if message is None or message.action is not None or self.me is None:
            return
        if not self.webhook.accept(event.chat_id or 0, message.id):
            return
        try:
            chat = await event.get_chat()
            sender = await event.get_sender()
        except Exception:
            logger.warning("could not load incoming message context", exc_info=True)
            return
        text = message.message or ""
        payload = {
            "chat_id": event.chat_id,
            "chat": self.describe_entity(chat),
            "sender_id": message.sender_id,
            "sender_name": _sender_name(sender),
            "message_id": message.id,
            "text": text[:2000],
            "truncated": len(text) > 2000,
            "date": message.date.isoformat() if message.date else None,
            "has_media": message.media is not None,
            "is_private": event.is_private,
            "is_group": event.is_group,
        }
        self.webhook.dispatch(payload)


def _sender_name(sender: Any) -> str | None:
    if sender is None:
        return None
    if isinstance(sender, User):
        name = " ".join(part for part in (sender.first_name, sender.last_name) if part)
        return name or sender.username
    return getattr(sender, "title", None) or getattr(sender, "username", None)
