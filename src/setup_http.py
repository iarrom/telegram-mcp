"""Homepage login API. The QR itself is only returned to someone who knows the token."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from functools import wraps
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount
from starlette.staticfiles import StaticFiles

from src.auth import StaticTokenVerifier
from src.config import Settings
from src.setup_login import SetupLogin

NO_STORE = {"Cache-Control": "no-store"}


def register_setup_routes(
    server: MCPServer,
    settings: Settings,
    setup: SetupLogin | None,
    static_dir: Path | None,
) -> None:
    verifier = StaticTokenVerifier(settings.mcp_auth_token)

    def protected(handler: Callable[[Request], Awaitable[Response]]) -> Callable[[Request], Awaitable[Response]]:
        @wraps(handler)
        async def wrapped(request: Request) -> Response:
            if await verifier.verify_token(_bearer(request)) is None:
                return JSONResponse({"error": "unauthorized"}, status_code=401, headers=NO_STORE)
            if setup is None:
                return JSONResponse({"error": "setup is unavailable"}, status_code=404, headers=NO_STORE)
            return await handler(request)

        return wrapped

    @server.custom_route("/api/setup/status", methods=["GET"])
    @protected
    async def status(_: Request) -> Response:
        assert setup is not None
        return JSONResponse(await setup.status(), headers=NO_STORE)

    @server.custom_route("/api/setup/start", methods=["POST"])
    @protected
    async def start(_: Request) -> Response:
        assert setup is not None
        return JSONResponse(await setup.start(), headers=NO_STORE)

    @server.custom_route("/api/setup/password", methods=["POST"])
    @protected
    async def password(request: Request) -> Response:
        assert setup is not None
        try:
            payload = await request.json()
        except (json.JSONDecodeError, ValueError):
            payload = None
        value = ""
        if isinstance(payload, dict):
            value = str(payload.get("password") or "")
        if not value or len(value) > 256:
            return JSONResponse(
                {"state": "error", "detail": "Введите пароль", "qr_svg": ""},
                status_code=400,
                headers=NO_STORE,
            )
        return JSONResponse(await setup.submit_password(value), headers=NO_STORE)

    @server.custom_route("/api/setup/reset", methods=["POST"])
    @protected
    async def reset(_: Request) -> Response:
        assert setup is not None
        return JSONResponse(await setup.reset(), headers=NO_STORE)

    if static_dir is not None:
        server._custom_starlette_routes.append(
            Mount("/", app=StaticFiles(directory=static_dir, html=True), name="setup-ui")
        )


def _bearer(request: Request) -> str:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return ""
