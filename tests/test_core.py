"""Unit and HTTP checks that do not contact Telegram."""

from __future__ import annotations

import json
import os
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import uvicorn

from src.auth import StaticTokenVerifier
from src.config import Settings, load_dotenv, read_saved_session
from src.guardrails import Guardrails, PausedError, RateLimitError
from src.server import build_app
from src.setup_login import qr_svg
from src.tools import list_dialogs, send_file, send_message
from src.webhook import Webhook


class GuardrailTests(unittest.IsolatedAsyncioTestCase):
    async def test_pause_blocks_sends_until_resume(self) -> None:
        guard = Guardrails(per_minute=5, min_interval=0, state_path=None)
        guard.pause("manual")
        with self.assertRaises(PausedError):
            await guard.before_send()
        guard.resume()
        await guard.before_send()

    async def test_rate_limit_rejects_the_overflow_immediately(self) -> None:
        guard = Guardrails(per_minute=2, min_interval=0, max_wait=0, state_path=None)
        await guard.before_send()
        await guard.before_send()
        with self.assertRaises(RateLimitError):
            await guard.before_send()

    def test_pause_survives_a_restart(self) -> None:
        path = Path(self.id().replace(".", "_") + ".json")
        try:
            first = Guardrails(per_minute=5, min_interval=0, state_path=path)
            first.pause("manual")
            second = Guardrails(per_minute=5, min_interval=0, state_path=path)
            self.assertTrue(second.paused)
            self.assertEqual(second.pause_reason, "manual")
        finally:
            path.unlink(missing_ok=True)


class AuthTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_the_configured_token_is_accepted(self) -> None:
        verifier = StaticTokenVerifier("correct-token-value")
        self.assertIsNone(await verifier.verify_token("wrong-token-value!"))
        self.assertIsNone(await verifier.verify_token("correct-token-valu"))
        accepted = await verifier.verify_token("correct-token-value")
        self.assertIsNotNone(accepted)
        assert accepted is not None
        self.assertEqual(accepted.scopes, ["mcp"])


class WebhookTests(unittest.TestCase):
    def test_duplicate_messages_are_ignored(self) -> None:
        webhook = Webhook(url=None, secret=None)
        self.assertTrue(webhook.accept(10, 4))
        self.assertFalse(webhook.accept(10, 4))
        self.assertTrue(webhook.accept(10, 5))


class ToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_send_requires_text_and_a_real_url(self) -> None:
        service = _FakeTelegram()
        empty = json.loads(await send_message(service, "Ada", "  "))
        self.assertFalse(empty["ok"])

        bad_url = json.loads(await send_file(service, "Ada", "file:///tmp/secret"))
        self.assertFalse(bad_url["ok"])
        self.assertIn("http", bad_url["error"])

    async def test_paused_account_refuses_to_send(self) -> None:
        service = _FakeTelegram()
        service.guard.pause("manual")
        result = json.loads(await send_message(service, "Ada", "hello"))
        self.assertFalse(result["ok"])
        self.assertIn("paused", result["error"])

    async def test_disconnected_read_is_an_error_result(self) -> None:
        service = _FakeTelegram()

        async def disconnected() -> None:
            from src.tg_client import TelegramNotConnected

            raise TelegramNotConnected("Telegram is still connecting. Retry in a few seconds.")

        service.ensure_connected = disconnected  # type: ignore[method-assign]
        result = json.loads(await list_dialogs(service, limit=5))
        self.assertFalse(result["ok"])


class ConfigTests(unittest.TestCase):
    def test_dotenv_does_not_override_the_environment(self) -> None:
        path = Path("test.env")
        path.write_text("SAMPLE_KEY=from-file\n", encoding="utf-8")
        os.environ["SAMPLE_KEY"] = "from-env"
        try:
            load_dotenv(path)
            self.assertEqual(os.environ["SAMPLE_KEY"], "from-env")
        finally:
            del os.environ["SAMPLE_KEY"]
            path.unlink(missing_ok=True)

    def test_saved_session_is_read_from_disk(self) -> None:
        folder = Path("data-test-session")
        folder.mkdir(exist_ok=True)
        (folder / "session.txt").write_text("saved-session\n", encoding="utf-8")
        try:
            self.assertEqual(read_saved_session(folder), "saved-session")
        finally:
            (folder / "session.txt").unlink(missing_ok=True)
            folder.rmdir()


class QrTests(unittest.TestCase):
    def test_qr_is_a_local_svg(self) -> None:
        svg = qr_svg("tg://login?token=abc")
        self.assertTrue(svg.startswith("<svg"))
        self.assertNotIn("<script", svg.lower())


class HttpTests(unittest.TestCase):
    def test_health_is_public_and_mcp_requires_the_bearer_token(self) -> None:
        settings = Settings(
            api_id=1,
            api_hash="hash",
            session_string="session",
            mcp_auth_token="test-token-12345678",
            host="127.0.0.1",
            port=9,
            public_base_url="http://127.0.0.1:9",
            webhook_url=None,
            webhook_secret=None,
            rate_limit_per_minute=12,
            min_send_interval_seconds=0,
            data_dir=Path("."),
        )
        app = build_app(settings, _FakeTelegram())
        config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        try:
            _wait_until_started(server)
            port = server.servers[0].sockets[0].getsockname()[1]
            health = json.loads(_request(port, "GET", "/health"))
            self.assertEqual(health["status"], "ok")
            self.assertTrue(health["telegram_connected"])

            with self.assertRaises(urllib.error.HTTPError) as unauthenticated:
                _request(port, "POST", "/mcp", body=b"{}")
            self.assertEqual(unauthenticated.exception.code, 401)

            with self.assertRaises(urllib.error.HTTPError) as wrong_token:
                _request(port, "POST", "/mcp", body=b"{}", token="not-the-token")
            self.assertEqual(wrong_token.exception.code, 401)

            initialize = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "0"},
                },
            }
            raw = _request(port, "POST", "/mcp", body=json.dumps(initialize).encode(), token=settings.mcp_auth_token)
            self.assertIn("telegram-mcp", raw)

            listed = _request(
                port,
                "POST",
                "/mcp",
                body=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).encode(),
                token=settings.mcp_auth_token,
            )
            for name in (
                "list_dialogs",
                "get_messages",
                "search_messages",
                "send_message",
                "send_gif",
                "send_file",
                "react_to_message",
                "mark_as_read",
            ):
                self.assertIn(name, listed)
        finally:
            server.should_exit = True
            thread.join(timeout=5)

    def test_setup_api_requires_the_same_token(self) -> None:
        settings = Settings(
            api_id=1,
            api_hash="hash",
            session_string="",
            mcp_auth_token="test-token-12345678",
            host="127.0.0.1",
            port=9,
            public_base_url="http://127.0.0.1:9",
            webhook_url=None,
            webhook_secret=None,
            rate_limit_per_minute=12,
            min_send_interval_seconds=0,
            data_dir=Path("."),
        )
        app = build_app(settings, _FakeTelegram(), _FakeSetup())
        config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        try:
            _wait_until_started(server)
            port = server.servers[0].sockets[0].getsockname()[1]
            with self.assertRaises(urllib.error.HTTPError) as missing:
                _request(port, "GET", "/api/setup/status")
            self.assertEqual(missing.exception.code, 401)

            status = json.loads(_request(port, "GET", "/api/setup/status", token=settings.mcp_auth_token))
            self.assertEqual(status["state"], "idle")
            self.assertNotIn("session", json.dumps(status))

            with self.assertRaises(urllib.error.HTTPError) as empty_password:
                _request(
                    port,
                    "POST",
                    "/api/setup/password",
                    body=b'{"password":""}',
                    token=settings.mcp_auth_token,
                )
            self.assertEqual(empty_password.exception.code, 400)
        finally:
            server.should_exit = True
            thread.join(timeout=5)


class _FakeSetup:
    async def status(self) -> dict[str, str]:
        return {"state": "idle", "detail": "", "qr_svg": ""}

    async def start(self) -> dict[str, str]:
        return {"state": "pending", "detail": "", "qr_svg": "<svg></svg>"}

    async def submit_password(self, password: str) -> dict[str, str]:
        return {"state": "connected", "detail": "", "qr_svg": ""}

    async def reset(self) -> dict[str, str]:
        return {"state": "idle", "detail": "", "qr_svg": ""}


class _FakeTelegram:
    def __init__(self) -> None:
        self.guard = Guardrails(per_minute=10, min_interval=0, state_path=None)
        self.max_upload_bytes = 1024
        self._connected = False

    @property
    def is_connected(self) -> bool:
        return self._connected

    async def start(self) -> None:
        self._connected = True

    async def stop(self) -> None:
        self._connected = False

    async def ensure_connected(self) -> None:
        return None

    async def resolve_chat(self, chat: str) -> str:
        return chat

    def describe_entity(self, entity: object) -> dict[str, object]:
        return {"id": 1, "title": str(entity), "username": None, "kind": "private"}


def _wait_until_started(server: uvicorn.Server) -> None:
    for _ in range(100):
        if server.started:
            return
        threading.Event().wait(0.05)
    raise TimeoutError("server did not start")


def _request(port: int, method: str, path: str, body: bytes | None = None, token: str | None = None) -> str:
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.read().decode()


if __name__ == "__main__":
    unittest.main()
