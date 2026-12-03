"""Long-lived Telethon client."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any

from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.tl.types import Channel, Chat, User

from src.guardrails import Guardrails
from src.media import describe_media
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
        session_path: Path,
        guard: Guardrails,
        webhook: Webhook,
        max_upload_bytes: int = 20 * 1024 * 1024,
        max_download_bytes: int = 20 * 1024 * 1024,
    ) -> None:
        self.guard = guard
        self.webhook = webhook
        self.max_upload_bytes = max_upload_bytes
        self.max_download_bytes = max_download_bytes
        self.me: User | None = None
        self.client: TelegramClient | None = None
        self._api_id = api_id
        self._api_hash = api_hash
        self._session_string = session_string.strip()
        self._session_path = session_path
        self._stopping = False
        self._runner: asyncio.Task[None] | None = None
        self._handlers_ready = False
        self._resume = asyncio.Event()
        if self._session_string:
            self._resume.set()

    @property
    def is_connected(self) -> bool:
        return self.client is not None and self.client.is_connected() and self.me is not None

    @property
    def has_session(self) -> bool:
        return bool(self._session_string)

    async def start(self) -> None:
        self._stopping = False
        self._runner = asyncio.create_task(self._run(), name="telegram-connection")

    async def stop(self) -> None:
        self._stopping = True
        self._resume.set()
        if self.client is not None and self.client.is_connected():
            await self.client.disconnect()
        if self._runner is not None:
            self._runner.cancel()
            try:
                await self._runner
            except asyncio.CancelledError:
                pass

    async def adopt_session(self, session_string: str) -> None:
        """Replace the saved login and reconnect. The string stays on disk."""
        cleaned = session_string.strip()
        if not cleaned:
            raise ValueError("empty session")
        self._write_session(cleaned)
        self._session_string = cleaned
        self.me = None
        self._handlers_ready = False
        previous = self.client
        self.client = None
        if previous is not None and previous.is_connected():
            await previous.disconnect()
        self._resume.set()

    async def clear_session(self) -> None:
        """Log this server out of Telegram and forget the saved session."""
        self._session_string = ""
        self.me = None
        self._handlers_ready = False
        self._session_path.unlink(missing_ok=True)
        previous = self.client
        self.client = None
        if previous is not None and previous.is_connected():
            try:
                await previous.log_out()
            except Exception:
                logger.warning("telegram logout failed", exc_info=True)
                if previous.is_connected():
                    await previous.disconnect()
        self._resume.set()

    async def ensure_connected(self) -> None:
        if not self.is_connected:
            raise TelegramNotConnected("Telegram is not logged in. Open the service homepage and scan the QR code.")

    def _make_client(self, session_string: str) -> TelegramClient:
        return TelegramClient(
            StringSession(session_string),
            self._api_id,
            self._api_hash,
            connection_retries=5,
            retry_delay=2,
            auto_reconnect=True,
        )

    def _write_session(self, session_string: str) -> None:
        self._session_path.parent.mkdir(parents=True, exist_ok=True)
        self._session_path.write_text(session_string + "\n", encoding="utf-8")
        os.chmod(self._session_path, 0o600)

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
            session_string = self._session_string
            if not session_string:
                self._resume.clear()
                if not self._session_string:
                    await self._resume.wait()
                continue
            client = self._make_client(session_string)
            self.client = client
            try:
                await client.connect()
                if not await client.is_user_authorized():
                    logger.error("Saved Telegram session is not authorized. Sign in again from the homepage.")
                    await client.disconnect()
                    await asyncio.sleep(30)
                    continue
                self.me = await client.get_me()
                self._handlers_ready = False
                self._install_handlers()
                logger.info("Telegram connected as id=%s", self.me.id)
                delay = 1
                await client.run_until_disconnected()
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
            "media": describe_media(message),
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
