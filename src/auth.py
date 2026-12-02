"""Static bearer-token check for remote MCP clients."""

from __future__ import annotations

import hmac

from mcp.server.auth.provider import AccessToken, TokenVerifier


class StaticTokenVerifier(TokenVerifier):
    def __init__(self, token: str) -> None:
        self._token = token.encode("utf-8")

    @property
    def configured(self) -> bool:
        return bool(self._token)

    def replace(self, token: str) -> None:
        self._token = token.encode("utf-8")

    async def verify_token(self, token: str) -> AccessToken | None:
        if not self._token:
            return None
        candidate = token.encode("utf-8")
        if len(candidate) != len(self._token) or not hmac.compare_digest(candidate, self._token):
            return None
        return AccessToken(token=token, client_id="telegram-mcp", scopes=["mcp"])
