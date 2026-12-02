"""Remote Streamable HTTP MCP server."""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src import tools as telegram_tools
from src.auth import StaticTokenVerifier
from src.config import Settings
from src.guardrails import Guardrails
from src.setup_http import register_setup_routes
from src.setup_login import SetupLogin
from src.tg_client import TelegramService
from src.updater import Updater
from src.webhook import Webhook

logger = logging.getLogger(__name__)

INSTRUCTIONS = (
    "You are connected to the owner's Telegram account and can read every private chat, "
    "group, and channel the account can see, then send text, GIFs, files, and reactions as that person. "
    "Read the relevant chat before you write. Keep outgoing messages short and specific. "
    "Use chat ids returned by list_dialogs when you call another tool. "
    "If a tool returns paused, flood wait, or rate limit, stop sending. "
    "The owner pauses sending by writing /stop to Saved Messages and resumes with /start. "
    "Use check_update to compare this server with the latest GitHub release, update_server to install it, "
    "and set_auto_update to install later releases without another call."
)


def build_server(
    settings: Settings,
    service: TelegramService,
    setup: SetupLogin | None = None,
    static_dir: Path | None = None,
    updater: Updater | None = None,
) -> MCPServer:
    updater = updater or Updater.from_settings(settings)

    @asynccontextmanager
    async def lifespan(_: MCPServer) -> AsyncIterator[dict[str, object]]:
        await service.start()
        await updater.start()
        try:
            yield {"telegram": service, "updater": updater}
        finally:
            await updater.stop()
            await service.stop()

    verifier = StaticTokenVerifier(settings.mcp_auth_token)
    server = MCPServer(
        "telegram-mcp",
        instructions=INSTRUCTIONS,
        lifespan=lifespan,
        token_verifier=verifier,
        auth=AuthSettings(
            issuer_url=settings.public_base_url,
            resource_server_url=settings.public_base_url,
            required_scopes=["mcp"],
            validate_token_resource=False,
        ),
    )
    _register_tools(server, service, updater)
    _register_routes(server, service, settings, setup, static_dir, updater, verifier)
    return server


def build_app(
    settings: Settings,
    service: TelegramService,
    setup: SetupLogin | None = None,
    static_dir: Path | None = None,
    updater: Updater | None = None,
):
    server = build_server(settings, service, setup, static_dir, updater)
    # host 0.0.0.0 keeps DNS-rebinding protection off so a public Railway host is accepted.
    # The bearer token is what protects /mcp. /health stays public for the platform probe.
    app = server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        # JSON responses avoid SSE buffering on ordinary HTTPS proxies.
        json_response=True,
        host="0.0.0.0",
    )
    app.add_middleware(SecurityHeaders)
    return app


class SecurityHeaders:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.extend(
                    (
                        (b"x-frame-options", b"DENY"),
                        (b"x-content-type-options", b"nosniff"),
                        (b"referrer-policy", b"no-referrer"),
                        (b"x-robots-tag", b"noindex"),
                    )
                )
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_headers)


def _register_tools(server: MCPServer, service: TelegramService, updater: Updater) -> None:
    @server.tool(name="list_dialogs")
    async def list_dialogs(limit: int = 30, unread_only: bool = False) -> str:
        """List private chats, groups, and channels on the connected account.

        limit: how many dialogs to return, from 1 to 100.
        unread_only: when true, keep only dialogs with unread messages.
        """
        return await telegram_tools.list_dialogs(service, limit=limit, unread_only=unread_only)

    @server.tool(name="get_messages")
    async def get_messages(chat: str, limit: int = 20) -> str:
        """Read recent messages from one private chat, group, or channel.

        chat: username, phone, dialog title, numeric id, or "saved" for Saved Messages.
        limit: how many messages to return, from 1 to 50. Oldest of the batch is first.
        """
        return await telegram_tools.get_messages(service, chat=chat, limit=limit)

    @server.tool(name="search_messages")
    async def search_messages(query: str, chat: str | None = None, limit: int = 20) -> str:
        """Search message text across one chat, or across the whole account when chat is omitted.

        query: text to find.
        chat: optional chat selector. Omit it to search everywhere.
        limit: how many matches to return, from 1 to 30.
        """
        return await telegram_tools.search_messages(service, query=query, chat=chat, limit=limit)

    @server.tool(name="send_message")
    async def send_message(chat: str, text: str, reply_to: int | None = None) -> str:
        """Send a text message as the account owner.

        chat: username, phone, dialog title, numeric id, or "saved".
        text: message body, up to 4096 characters.
        reply_to: optional message id to reply to.
        """
        return await telegram_tools.send_message(service, chat=chat, text=text, reply_to=reply_to)

    @server.tool(name="send_gif")
    async def send_gif(chat: str, query: str) -> str:
        """Send a GIF as the account owner.

        query: words for Telegram's GIF search, or a direct http(s) URL of a GIF.
        chat: username, phone, dialog title, numeric id, or "saved".
        """
        return await telegram_tools.send_gif(service, chat=chat, query=query)

    @server.tool(name="send_file")
    async def send_file(chat: str, url: str, caption: str | None = None) -> str:
        """Download an http(s) file (up to 20 MB) and send it as the account owner.

        url: direct file link.
        caption: optional text sent with the file.
        chat: username, phone, dialog title, numeric id, or "saved".
        """
        return await telegram_tools.send_file(service, chat=chat, url=url, caption=caption)

    @server.tool(name="react_to_message")
    async def react_to_message(chat: str, message_id: int, emoji: str) -> str:
        """Put an emoji reaction on a message. Pass an empty emoji to clear it.

        chat: username, phone, dialog title, numeric id, or "saved".
        message_id: id from get_messages or search_messages.
        emoji: one emoji such as ❤ or 👍.
        """
        return await telegram_tools.react_to_message(service, chat=chat, message_id=message_id, emoji=emoji)

    @server.tool(name="mark_as_read")
    async def mark_as_read(chat: str) -> str:
        """Mark a chat as read on the connected account.

        chat: username, phone, dialog title, numeric id, or "saved".
        """
        return await telegram_tools.mark_as_read(service, chat=chat)

    @server.tool(name="check_update")
    async def check_update(force: bool = False) -> str:
        """Compare the running version with the latest GitHub release.

        force: when true, ignore the five-minute cache and ask GitHub again.
        """
        return await telegram_tools.check_update(updater, force=force)

    @server.tool(name="update_server")
    async def update_server(force: bool = False) -> str:
        """Install the latest GitHub release.

        Railway deploys the commit the release tag points at. Docker sends UPDATE_WEBHOOK_URL.
        With neither one configured, the result says which variables to set.
        force: deploy again even when this release was already requested, or when versions already match.
        """
        return await telegram_tools.update_server(updater, force=force)

    @server.tool(name="set_auto_update")
    async def set_auto_update(enabled: bool) -> str:
        """Turn automatic installs on or off.

        enabled: when true, a newer GitHub release is installed on the next check.
        The choice is stored in data/updater.json and kept across restarts.
        """
        return telegram_tools.set_auto_update(updater, enabled)


def _register_routes(
    server: MCPServer,
    service: TelegramService,
    settings: Settings,
    setup: SetupLogin | None,
    static_dir: Path | None,
    updater: Updater,
    verifier: StaticTokenVerifier,
) -> None:
    if static_dir is None:

        @server.custom_route("/", methods=["GET"])
        async def root(_: Request) -> Response:
            return JSONResponse(
                {
                    "service": "telegram-mcp",
                    "version": updater.current_version,
                    "mcp": "/mcp",
                    "health": "/health",
                }
            )

    @server.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> Response:
        info = updater.cached()
        return JSONResponse(
            {
                "status": "ok",
                "telegram_connected": service.is_connected,
                "paused": service.guard.paused,
                "version": info.current_version,
                "latest_version": info.latest_version,
                "update_available": info.update_available,
                "auto_update": updater.auto_update,
            }
        )

    register_setup_routes(server, settings, setup, static_dir, verifier)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = Settings.from_env()
    service = TelegramService(
        api_id=settings.api_id,
        api_hash=settings.api_hash,
        session_string=settings.session_string,
        session_path=settings.data_dir / "session.txt",
        guard=Guardrails(
            settings.rate_limit_per_minute,
            settings.min_send_interval_seconds,
            state_path=settings.data_dir / "state.json",
        ),
        webhook=Webhook(settings.webhook_url, settings.webhook_secret),
        max_upload_bytes=settings.max_upload_bytes,
    )
    setup = SetupLogin(service, settings.api_id, settings.api_hash)
    app = build_app(settings, service, setup, _static_dir())
    logger.info("telegram-mcp listening on %s:%s", settings.host, settings.port)
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="info")


def _static_dir() -> Path | None:
    raw = os.environ.get("SETUP_STATIC_DIR", "")
    path = Path(raw) if raw else Path(__file__).resolve().parent.parent / "setup_static"
    return path if path.is_dir() else None


if __name__ == "__main__":
    main()
