"""Media metadata and short-lived download tickets.

Tickets remember which Telegram message to fetch. The bytes stay in Telegram
until a client opens the link, and the link dies after a few minutes.
"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

MEDIA_TTL_SECONDS = 300
MAX_MEDIA_TICKETS = 256

_KINDS = ("voice", "video_note", "audio", "video", "photo", "sticker", "document")
_TIMED_KINDS = {"voice", "video_note", "audio", "video"}
_DEFAULT_MIME = {
    "voice": "audio/ogg",
    "video_note": "video/mp4",
    "audio": "audio/mpeg",
    "video": "video/mp4",
    "photo": "image/jpeg",
    "sticker": "image/webp",
    "document": "application/octet-stream",
    "other": "application/octet-stream",
}
_DEFAULT_FILENAME = {
    "voice": "voice.ogg",
    "video_note": "video_note.mp4",
    "audio": "audio.mp3",
    "video": "video.mp4",
    "photo": "photo.jpg",
    "sticker": "sticker.webp",
    "document": "file.bin",
    "other": "file.bin",
}


@dataclass
class MediaTicket:
    token: str
    chat: str
    chat_id: int | None
    message_id: int
    mime_type: str | None
    filename: str
    file_size: int | None
    kind: str
    duration: int | None
    expires_at: float


class MediaStore:
    """In-memory map from an unguessable token to a Telegram message."""

    def __init__(self, ttl_seconds: int = MEDIA_TTL_SECONDS, max_entries: int = MAX_MEDIA_TICKETS) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_entries = max(1, max_entries)
        self._items: dict[str, MediaTicket] = {}

    def issue(
        self,
        *,
        chat: str,
        chat_id: int | None,
        message_id: int,
        mime_type: str | None,
        filename: str,
        file_size: int | None,
        kind: str,
        duration: int | None,
    ) -> MediaTicket:
        self._purge()
        while len(self._items) >= self.max_entries:
            oldest = min(self._items.values(), key=lambda item: item.expires_at)
            self._items.pop(oldest.token, None)
        token = secrets.token_urlsafe(32)
        while token in self._items:
            token = secrets.token_urlsafe(32)
        ticket = MediaTicket(
            token=token,
            chat=chat,
            chat_id=chat_id,
            message_id=message_id,
            mime_type=mime_type,
            filename=filename,
            file_size=file_size,
            kind=kind,
            duration=duration,
            expires_at=time.monotonic() + self.ttl_seconds,
        )
        self._items[token] = ticket
        return ticket

    def get(self, token: str) -> MediaTicket | None:
        self._purge()
        return self._items.get(token)

    def _purge(self) -> None:
        now = time.monotonic()
        expired = [token for token, item in self._items.items() if item.expires_at <= now]
        for token in expired:
            del self._items[token]


def describe_media(message: Any) -> dict[str, Any] | None:
    """Describe downloadable media on a Telethon message.

    Link previews are ignored. Voice notes and round videos are reported
    before the generic video or document they also match.
    """
    if message is None:
        return None
    media_obj = _safe_getattr(message, "media")
    if type(media_obj).__name__ == "MessageMediaWebPage":
        return None
    kind = _media_kind(message)
    if kind is None:
        return None
    mime_type = _text(_file_value(message, "mime_type")) or _DEFAULT_MIME.get(kind)
    filename = _safe_filename(_text(_file_value(message, "name")), _DEFAULT_FILENAME.get(kind, "file.bin"))
    return {
        "kind": kind,
        "mime_type": mime_type,
        "duration": _duration(_file_value(message, "duration")),
        "file_size": _file_size(_file_value(message, "size")),
        "filename": filename,
    }


def media_marker(media: dict[str, Any]) -> str:
    """Short dialog preview such as ``[voice 12s]`` or ``[photo]``."""
    kind = str(media.get("kind") or "media")
    duration = media.get("duration")
    if isinstance(duration, int) and not isinstance(duration, bool) and kind in _TIMED_KINDS:
        return f"[{kind} {duration}s]"
    return f"[{kind}]"


def content_disposition(filename: str) -> str:
    """Attachment header that stays latin-1 safe for Starlette."""
    original = _safe_filename(filename, "file.bin")
    ascii_name = original.encode("ascii", "ignore").decode().strip() or "file.bin"
    ascii_name = ascii_name.replace('"', "")
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(original)}"


def _media_kind(message: Any) -> str | None:
    for kind in _KINDS:
        if _safe_getattr(message, kind) is not None:
            return kind
    if _safe_getattr(message, "media") is not None:
        return "other"
    return None


def _safe_getattr(obj: Any, name: str) -> Any:
    try:
        return getattr(obj, name)
    except Exception:
        return None


def _file_value(message: Any, name: str) -> Any:
    file = _safe_getattr(message, "file")
    if file is None:
        return None
    return _safe_getattr(file, name)


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def _duration(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value < 0:
        return None
    return int(round(value))


def _file_size(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0:
        return None
    return value


def _safe_filename(name: str | None, fallback: str) -> str:
    if not name:
        return fallback
    cleaned = name.replace("\\", "/").split("/")[-1].strip()
    cleaned = "".join(ch for ch in cleaned if ch.isprintable() and ch not in {'"', ";", "\r", "\n"})
    if not cleaned or cleaned in {".", ".."}:
        return fallback
    return cleaned[:180]
