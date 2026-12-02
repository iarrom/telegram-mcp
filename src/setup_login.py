"""QR login that saves a Telethon session on the server."""

from __future__ import annotations

import asyncio
import logging

import segno
from telethon import TelegramClient
from telethon.errors import FloodWaitError, PasswordHashInvalidError, SessionPasswordNeededError
from telethon.sessions import StringSession

from src.tg_client import TelegramService

logger = logging.getLogger(__name__)


def qr_svg(url: str) -> str:
    """Build a QR image locally. The login URL never goes to a third party."""
    svg = segno.make(url, error="m").svg_inline(scale=4, border=4, dark="#000000", light="#ffffff")
    if svg.startswith("<?xml"):
        svg = svg.split("?>", 1)[1]
    svg = svg.strip()
    # A viewBox lets the page scale the whole code. Fixed pixel width gets clipped.
    if "viewBox" not in svg and 'width="' in svg and 'height="' in svg:
        width = svg.split('width="', 1)[1].split('"', 1)[0]
        height = svg.split('height="', 1)[1].split('"', 1)[0]
        svg = svg.replace(
            f'width="{width}" height="{height}"',
            f'viewBox="0 0 {width} {height}" width="100%" height="100%"',
            1,
        )
    return svg


class SetupLogin:
    def __init__(self, service: TelegramService, api_id: int, api_hash: str) -> None:
        self._service = service
        self._api_id = api_id
        self._api_hash = api_hash
        self._lock = asyncio.Lock()
        self._client: TelegramClient | None = None
        self._task: asyncio.Task[None] | None = None
        self._password: asyncio.Future[str] | None = None
        self._state = "idle"
        self._detail = ""
        self._svg = ""

    async def status(self) -> dict[str, str]:
        if self._state == "connected" or self._service.is_connected:
            return {"state": "connected", "detail": "", "qr_svg": ""}
        if self._service.has_session and self._state in {"idle", "error"}:
            return {"state": "connecting", "detail": self._detail, "qr_svg": ""}
        return {
            "state": self._state,
            "detail": self._detail,
            "qr_svg": self._svg if self._state == "pending" else "",
        }

    async def start(self) -> dict[str, str]:
        async with self._lock:
            if self._service.is_connected or self._state == "connected":
                return await self.status()
            if self._state in {"pending", "password"} and self._task is not None and not self._task.done():
                return await self.status()
            await self._cancel_locked()
            client = TelegramClient(StringSession(), self._api_id, self._api_hash, connection_retries=3, retry_delay=1)
            try:
                await client.connect()
                qr = await client.qr_login()
            except FloodWaitError as exc:
                if client.is_connected():
                    await client.disconnect()
                self._state = "error"
                self._detail = f"Telegram просит подождать {exc.seconds} секунд."
                self._svg = ""
                return await self.status()
            except Exception:
                logger.exception("could not start qr login")
                if client.is_connected():
                    await client.disconnect()
                self._state = "error"
                self._detail = "Не удалось начать вход. Проверь API ID и API HASH и попробуй снова."
                self._svg = ""
                return await self.status()
            self._client = client
            self._svg = qr_svg(qr.url)
            self._state = "pending"
            self._detail = ""
            self._task = asyncio.create_task(self._watch(client, qr), name="telegram-qr-login")
            return await self.status()

    async def submit_password(self, password: str) -> dict[str, str]:
        pending = self._password
        if self._state != "password" or pending is None or pending.done():
            return {"state": "error", "detail": "Пароль сейчас не ожидается", "qr_svg": ""}
        pending.set_result(password)
        return await self.status()

    async def reset(self) -> dict[str, str]:
        async with self._lock:
            await self._cancel_locked()
            await self._service.clear_session()
            self._state = "idle"
            self._detail = ""
            self._svg = ""
            return await self.status()

    async def _cancel_locked(self) -> None:
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        client = self._client
        self._client = None
        if client is not None and client.is_connected():
            await client.disconnect()

    async def _watch(self, client: TelegramClient, qr: object) -> None:
        try:
            while True:
                try:
                    await qr.wait()  # type: ignore[attr-defined]
                    break
                except SessionPasswordNeededError:
                    await self._finish_password(client)
                    break
                except (TimeoutError, asyncio.TimeoutError):
                    await qr.recreate()  # type: ignore[attr-defined]
                    self._svg = qr_svg(qr.url)  # type: ignore[attr-defined]
            session = str(client.session.save())
            await self._service.adopt_session(session)
            self._state = "connected"
            self._detail = ""
            self._svg = ""
            logger.info("telegram qr login completed")
        except asyncio.CancelledError:
            raise
        except FloodWaitError as exc:
            self._state = "error"
            self._detail = f"Telegram просит подождать {exc.seconds} секунд."
            logger.warning("qr login hit a flood wait of %s seconds", exc.seconds)
        except Exception:
            logger.exception("qr login failed")
            self._state = "error"
            self._detail = "Не удалось завершить вход. Обнови страницу и попробуй снова."
        finally:
            self._password = None
            if self._client is client:
                self._client = None
            if client.is_connected():
                await client.disconnect()

    async def _finish_password(self, client: TelegramClient) -> None:
        while True:
            self._state = "password"
            self._svg = ""
            self._password = asyncio.get_running_loop().create_future()
            password = await self._password
            self._password = None
            try:
                await client.sign_in(password=password)
                return
            except PasswordHashInvalidError:
                self._detail = "Неверный пароль. Попробуй ещё раз."
