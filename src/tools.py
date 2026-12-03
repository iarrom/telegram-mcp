"""MCP tool implementations for the connected Telegram account."""

from __future__ import annotations

import base64
import json
import logging
import mimetypes
import os
import urllib.error
import urllib.request
from collections.abc import Awaitable
from dataclasses import asdict
from io import BytesIO
from typing import Any
from urllib.parse import unquote, urlparse

from telethon.errors import FloodWaitError, PeerFloodError, PremiumAccountRequiredError, RPCError, SlowModeWaitError
from telethon.tl.functions.messages import SendReactionRequest, TranscribeAudioRequest
from telethon.tl.types import ReactionEmoji

from src.guardrails import PausedError, RateLimitError
from src.media import MediaStore, MediaTicket, describe_media, media_marker
from src.tg_client import TelegramNotConnected, TelegramService
from src.updater import Updater, info_payload

logger = logging.getLogger(__name__)

MAX_TEXT = 4096
MAX_BASE64_BYTES = 4 * 1024 * 1024
_TRANSCRIBE_ATTEMPTS = 5
_TRANSCRIBE_DELAY = 2.0
_TRANSCRIBE_UNAVAILABLE = (
    "Telegram could not transcribe this voice or video note "
    "(Premium or a remaining free transcription may be required). "
    "Use get_media to download it and transcribe it elsewhere."
)


def ok(payload: dict[str, Any]) -> str:
    return json.dumps({"ok": True, **payload}, ensure_ascii=False, default=str)


def fail(error: object) -> str:
    return json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False)


async def run(tg: TelegramService, action: Awaitable[str]) -> str:
    try:
        return await action
    except (PausedError, RateLimitError, LookupError, TelegramNotConnected) as exc:
        return fail(exc)
    except FloodWaitError as exc:
        return fail(f"Telegram flood wait, retry after {exc.seconds} seconds")
    except SlowModeWaitError as exc:
        return fail(f"Telegram slow mode, retry after {exc.seconds} seconds")
    except PeerFloodError:
        tg.guard.pause("peer_flood")
        return fail("Telegram peer flood protection. Sending was paused; send /start to Saved Messages later.")
    except Exception as exc:
        logger.exception("telegram tool failed")
        return fail(f"{type(exc).__name__}: {exc}")


def _limit(value: int, default: int, upper: int) -> int:
    if value <= 0:
        return default
    return min(value, upper)


async def list_dialogs(
    tg: TelegramService,
    limit: int = 30,
    unread_only: bool = False,
    query: str | None = None,
    offset: int = 0,
) -> str:
    async def action() -> str:
        await tg.ensure_connected()
        if offset < 0:
            raise LookupError("offset must be non-negative")
        bounded = _limit(limit, 30, 100)
        needle = (query or "").strip().casefold()
        dialogs: list[dict[str, Any]] = []
        matched = 0
        has_more = False
        scan_cap = None if (unread_only or needle or offset > 0) else bounded + 1
        async for dialog in tg.client.iter_dialogs(limit=scan_cap):
            if unread_only and dialog.unread_count <= 0:
                continue
            described = tg.describe_entity(dialog.entity)
            if needle:
                haystack = f"{described.get('title') or ''} {described.get('username') or ''}".casefold()
                if needle not in haystack:
                    continue
            matched += 1
            if matched <= offset:
                continue
            if len(dialogs) >= bounded:
                has_more = True
                break
            preview = ""
            if dialog.message is not None and dialog.message.message:
                preview = " ".join(dialog.message.message.split())[:180]
            elif dialog.message is not None:
                described_media = describe_media(dialog.message)
                if described_media is not None:
                    preview = media_marker(described_media)
            dialogs.append(
                {
                    **described,
                    "unread": dialog.unread_count,
                    "pinned": bool(getattr(dialog, "pinned", False)),
                    "last_message": preview,
                }
            )
        return ok(
            {
                "dialogs": dialogs,
                "has_more": has_more,
                "next_offset": offset + len(dialogs) if has_more else None,
            }
        )

    return await run(tg, action())


async def get_messages(
    tg: TelegramService,
    chat: str,
    limit: int = 20,
    before_id: int | None = None,
    after_id: int | None = None,
) -> str:
    async def action() -> str:
        if before_id is not None and before_id <= 0:
            raise LookupError("before_id must be positive")
        if after_id is not None and after_id <= 0:
            raise LookupError("after_id must be positive")
        entity = await tg.resolve_chat(chat)
        bounded = _limit(limit, 20, 200)
        kwargs: dict[str, Any] = {"limit": bounded + 1}
        if before_id is not None:
            kwargs["offset_id"] = before_id
        if after_id is not None:
            kwargs["min_id"] = after_id
        messages = []
        async for message in tg.client.iter_messages(entity, **kwargs):
            messages.append(_message_dict(message))
        has_more = len(messages) > bounded
        if has_more:
            messages = messages[:bounded]
        messages.reverse()
        next_before_id = messages[0]["id"] if has_more and messages else None
        return ok(
            {
                "chat": tg.describe_entity(entity),
                "messages": messages,
                "has_more": has_more,
                "next_before_id": next_before_id,
            }
        )

    return await run(tg, action())


async def search_messages(tg: TelegramService, query: str, chat: str | None = None, limit: int = 20) -> str:
    async def action() -> str:
        await tg.ensure_connected()
        cleaned = query.strip()
        if not cleaned:
            raise LookupError("query is required")
        entity = await tg.resolve_chat(chat) if chat else None
        bounded = _limit(limit, 20, 30)
        messages = []
        async for message in tg.client.iter_messages(entity, search=cleaned, limit=bounded):
            item = _message_dict(message)
            item["chat_id"] = message.chat_id
            messages.append(item)
        messages.reverse()
        return ok({"query": cleaned, "messages": messages})

    return await run(tg, action())


async def send_message(tg: TelegramService, chat: str, text: str, reply_to: int | None = None) -> str:
    async def action() -> str:
        body = text.strip()
        if not body:
            raise LookupError("text is required")
        if len(body) > MAX_TEXT:
            raise LookupError(f"text is longer than {MAX_TEXT} characters")
        entity = await tg.resolve_chat(chat)
        await tg.guard.before_send()
        try:
            async with tg.client.action(entity, "typing"):
                await _pause_for_typing(body)
        except Exception:
            logger.debug("typing indicator failed", exc_info=True)
        sent = await tg.client.send_message(entity, body, reply_to=reply_to or None)
        return ok({"chat": tg.describe_entity(entity), "message_id": sent.id})

    return await run(tg, action())


async def send_gif(tg: TelegramService, chat: str, query: str) -> str:
    async def action() -> str:
        cleaned = query.strip()
        if not cleaned:
            raise LookupError("query is required")
        entity = await tg.resolve_chat(chat)
        await tg.guard.before_send()
        if cleaned.startswith(("http://", "https://")):
            sent = await _send_downloaded_file(tg, entity, cleaned, caption=None, force_gif=True)
            return ok({"chat": tg.describe_entity(entity), "message_id": sent.id, "source": "url"})

        results = await tg.client.inline_query("gif", cleaned[:80])
        if not results:
            raise LookupError(f"no GIF found for: {cleaned}")
        sent = await results[0].click(entity)
        return ok(
            {
                "chat": tg.describe_entity(entity),
                "query": cleaned,
                "message_id": getattr(sent, "id", None),
                "source": "gif",
            }
        )

    return await run(tg, action())


async def send_file(tg: TelegramService, chat: str, url: str, caption: str | None = None) -> str:
    async def action() -> str:
        entity = await tg.resolve_chat(chat)
        await tg.guard.before_send()
        text = (caption or "").strip() or None
        if text and len(text) > MAX_TEXT:
            raise LookupError(f"caption is longer than {MAX_TEXT} characters")
        sent = await _send_downloaded_file(tg, entity, url, caption=text, force_gif=False)
        return ok({"chat": tg.describe_entity(entity), "message_id": sent.id})

    return await run(tg, action())


async def react_to_message(tg: TelegramService, chat: str, message_id: int, emoji: str) -> str:
    async def action() -> str:
        if message_id <= 0:
            raise LookupError("message_id must be positive")
        entity = await tg.resolve_chat(chat)
        await tg.guard.before_send()
        reaction = [ReactionEmoji(emoticon=emoji)] if emoji.strip() else []
        peer = await tg.client.get_input_entity(entity)
        await tg.client(SendReactionRequest(peer=peer, msg_id=message_id, reaction=reaction))
        return ok({"chat": tg.describe_entity(entity), "message_id": message_id, "emoji": emoji.strip()})

    return await run(tg, action())


async def get_media(
    tg: TelegramService,
    store: MediaStore,
    public_base_url: str,
    chat: str,
    message_id: int,
    format: str = "url",
) -> str:
    async def action() -> str:
        if message_id <= 0:
            raise LookupError("message_id must be positive")
        chosen = (format or "url").strip().lower()
        if chosen not in {"url", "base64"}:
            raise LookupError("format must be url or base64")
        entity = await tg.resolve_chat(chat)
        message = await _load_message(tg, entity, message_id)
        media = describe_media(message)
        if media is None:
            raise LookupError("message has no media")
        limit = _download_limit(tg)
        size = media.get("file_size")
        if isinstance(size, int) and size > limit:
            raise LookupError(f"file is larger than {_size_label(limit)}")
        if chosen == "base64" and isinstance(size, int) and size > MAX_BASE64_BYTES:
            raise LookupError(f"file is larger than {_size_label(MAX_BASE64_BYTES)} for base64; use format url")
        payload: dict[str, Any] = {
            "chat": tg.describe_entity(entity),
            "message_id": message_id,
            "kind": media["kind"],
            "mime_type": media["mime_type"],
            "filename": media["filename"],
            "file_size": size,
            "duration": media["duration"],
        }
        if chosen == "url":
            ticket = store.issue(
                chat=chat,
                chat_id=_entity_id(entity),
                message_id=message_id,
                mime_type=media["mime_type"],
                filename=media["filename"],
                file_size=size if isinstance(size, int) else None,
                kind=media["kind"],
                duration=media["duration"] if isinstance(media["duration"], int) else None,
            )
            payload["download_url"] = f"{public_base_url.rstrip('/')}/media/{ticket.token}"
            payload["expires_in"] = store.ttl_seconds
            return ok(payload)

        data = await _download_for_base64(tg, message, limit)
        payload["file_size"] = len(data)
        payload["data_base64"] = base64.b64encode(data).decode("ascii")
        return ok(payload)

    return await run(tg, action())


async def transcribe_message(tg: TelegramService, chat: str, message_id: int) -> str:
    async def action() -> str:
        if message_id <= 0:
            raise LookupError("message_id must be positive")
        entity = await tg.resolve_chat(chat)
        message = await _load_message(tg, entity, message_id)
        media = describe_media(message)
        if media is None or media["kind"] not in {"voice", "video_note"}:
            raise LookupError("transcription supports voice messages and video notes only")
        transcribed = await _await_transcript(tg, entity, message_id)
        pending = bool(getattr(transcribed, "pending", False))
        return ok(
            {
                "chat": tg.describe_entity(entity),
                "message_id": message_id,
                "kind": media["kind"],
                "text": getattr(transcribed, "text", "") or "",
                "pending": pending,
                "transcription_id": getattr(transcribed, "transcription_id", None),
            }
        )

    return await run(tg, action())


async def read_media_ticket(tg: TelegramService, store: MediaStore, token: str) -> tuple[bytes, MediaTicket]:
    item = store.get(token)
    if item is None:
        raise LookupError("media link expired or not found")
    entity = await tg.resolve_chat(item.chat)
    message = await _load_message(tg, entity, item.message_id)
    data = await _download_limited(tg, message, _download_limit(tg))
    return data, item


async def mark_as_read(tg: TelegramService, chat: str) -> str:
    async def action() -> str:
        entity = await tg.resolve_chat(chat)
        await tg.guard.before_send()
        await tg.client.send_read_acknowledge(entity)
        return ok({"chat": tg.describe_entity(entity), "marked_read": True})

    return await run(tg, action())


def _message_dict(message: Any) -> dict[str, Any]:
    text = message.message or ""
    sender = message.sender
    return {
        "id": message.id,
        "date": message.date.isoformat() if message.date else None,
        "text": text[:2000],
        "truncated": len(text) > 2000,
        "out": bool(message.out),
        "sender_id": message.sender_id,
        "sender_name": _name(sender),
        "reply_to": getattr(getattr(message, "reply_to", None), "reply_to_msg_id", None),
        "has_media": getattr(message, "media", None) is not None,
        "media": describe_media(message),
    }


def _name(sender: Any) -> str | None:
    if sender is None:
        return None
    first = getattr(sender, "first_name", None)
    last = getattr(sender, "last_name", None)
    if first or last:
        return " ".join(part for part in (first, last) if part)
    return getattr(sender, "title", None) or getattr(sender, "username", None)


async def _load_message(tg: TelegramService, entity: Any, message_id: int) -> Any:
    message = await tg.client.get_messages(entity, ids=message_id)
    if isinstance(message, list):
        message = message[0] if message else None
    if message is None:
        raise LookupError("message not found")
    return message


async def _await_transcript(tg: TelegramService, entity: Any, message_id: int) -> Any:
    import asyncio

    peer = await tg.client.get_input_entity(entity)
    last: Any = None
    for attempt in range(_TRANSCRIBE_ATTEMPTS):
        try:
            last = await tg.client(TranscribeAudioRequest(peer=peer, msg_id=message_id))
        except PremiumAccountRequiredError as exc:
            raise LookupError(_TRANSCRIBE_UNAVAILABLE) from exc
        except RPCError as exc:
            code = (getattr(exc, "message", None) or "").upper()
            if code in {"PREMIUM_ACCOUNT_REQUIRED", "TRANSCRIPTION_FAILED"}:
                raise LookupError(_TRANSCRIBE_UNAVAILABLE) from exc
            raise
        if not getattr(last, "pending", False):
            return last
        if attempt + 1 < _TRANSCRIBE_ATTEMPTS:
            await asyncio.sleep(_TRANSCRIBE_DELAY)
    return last


async def _download_for_base64(tg: TelegramService, message: Any, download_limit: int) -> bytes:
    limit = min(download_limit, MAX_BASE64_BYTES)
    try:
        return await _download_limited(tg, message, limit)
    except LookupError as exc:
        if "larger than" in str(exc):
            raise LookupError(f"file is larger than {_size_label(limit)} for base64; use format url") from exc
        raise


async def _download_limited(tg: TelegramService, message: Any, limit: int) -> bytes:
    def on_progress(received: int, total: int | None) -> None:
        if (total is not None and total > limit) or received > limit:
            raise LookupError(f"file is larger than {_size_label(limit)}")

    try:
        data = await tg.client.download_media(message, file=bytes, progress_callback=on_progress)
    except LookupError:
        raise
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise LookupError("could not download media")
    if len(data) > limit:
        raise LookupError(f"file is larger than {_size_label(limit)}")
    return bytes(data)


def _download_limit(tg: TelegramService) -> int:
    raw = getattr(tg, "max_download_bytes", None)
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    return 20 * 1024 * 1024


def _size_label(limit: int) -> str:
    megabyte = 1024 * 1024
    if limit >= megabyte and limit % megabyte == 0:
        return f"{limit // megabyte} MB"
    return f"{limit} bytes"


def _entity_id(entity: Any) -> int | None:
    if isinstance(entity, int) and not isinstance(entity, bool):
        return entity
    value = getattr(entity, "id", None)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


async def _pause_for_typing(text: str) -> None:
    import asyncio

    delay = min(3.0, 0.4 + len(text) / 80)
    await asyncio.sleep(delay)


async def _send_downloaded_file(
    tg: TelegramService,
    entity: Any,
    url: str,
    *,
    caption: str | None,
    force_gif: bool,
) -> Any:
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise LookupError("url must be an http or https link")
    data, filename, content_type = await _download(url, tg.max_upload_bytes)
    stream = BytesIO(data)
    stream.name = filename
    is_gif = force_gif or filename.lower().endswith(".gif") or content_type == "image/gif"
    return await tg.client.send_file(
        entity,
        stream,
        caption=caption,
        force_document=not is_gif and not (content_type or "").startswith(("image/", "video/")),
        supports_streaming=is_gif or (content_type or "").startswith("video/"),
    )


async def _download(url: str, max_bytes: int) -> tuple[bytes, str, str | None]:
    import asyncio

    def fetch() -> tuple[bytes, str, str | None]:
        request = urllib.request.Request(url, headers={"User-Agent": "telegram-mcp"})
        with urllib.request.urlopen(request, timeout=30) as response:
            content_type = response.headers.get_content_type()
            disposition = response.headers.get("Content-Disposition", "")
            filename = _filename(url, content_type, disposition)
            data = response.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise LookupError(f"file is larger than {max_bytes // (1024 * 1024)} MB")
        if not data:
            raise LookupError("downloaded file is empty")
        return data, filename, content_type

    try:
        return await asyncio.to_thread(fetch)
    except urllib.error.URLError as exc:
        raise LookupError(f"could not download file: {exc.reason}") from exc


def _filename(url: str, content_type: str | None, disposition: str) -> str:
    if "filename=" in disposition:
        raw = disposition.split("filename=", 1)[1].strip().strip('"')
        name = os.path.basename(raw)
        if name:
            return name
    path_name = os.path.basename(unquote(urlparse(url).path))
    if path_name:
        return path_name
    extension = mimetypes.guess_extension(content_type or "") or ""
    return f"file{extension}"


async def check_update(updater: Updater, force: bool = False) -> str:
    info = await updater.check_for_update(force=force)
    return json.dumps(
        info_payload(info, mode=updater.mode, auto_update=updater.auto_update),
        ensure_ascii=False,
    )


async def update_server(updater: Updater, force: bool = False) -> str:
    action = await updater.apply_update(force=force)
    return json.dumps(asdict(action), ensure_ascii=False)


def set_auto_update(updater: Updater, enabled: bool) -> str:
    try:
        updater.set_auto_update(enabled)
    except OSError as exc:
        return fail(f"could not save auto-update setting: {exc}")
    return ok({"auto_update": updater.auto_update, "mode": updater.mode})
