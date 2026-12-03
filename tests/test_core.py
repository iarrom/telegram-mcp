"""Unit and HTTP checks that do not contact Telegram."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import uvicorn

from src.auth import StaticTokenVerifier
from src.config import Settings, load_dotenv, read_saved_session
from src.guardrails import Guardrails, PausedError, RateLimitError
from src.media import MediaStore, describe_media
from src.server import build_app
from src.setup_login import qr_svg
from src.tools import (
    check_update,
    get_media,
    get_messages,
    list_dialogs,
    send_file,
    send_message,
    set_auto_update,
    transcribe_message,
    update_server,
)
from src.updater import Updater
from src.version import __version__, is_newer, parse_version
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

    def test_update_settings_come_from_the_environment(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            keys = {
                "TG_API_ID": "1",
                "TG_API_HASH": "hash",
                "MCP_AUTH_TOKEN": "test-token-12345678",
                "TG_SESSION_STRING": "session",
                "DATA_DIR": folder,
                "UPDATE_REPO": "iarrom/telegram-mcp",
                "UPDATE_CHECK_INTERVAL_SECONDS": "0",
                "AUTO_UPDATE": "yes",
                "RAILWAY_API_TOKEN": "tok",
                "RAILWAY_SERVICE_ID": "svc",
                "RAILWAY_ENVIRONMENT_ID": "env",
                "UPDATE_WEBHOOK_URL": "http://watchtower:8080/v1/update",
                "UPDATE_WEBHOOK_TOKEN": "hook",
                "MAX_DOWNLOAD_BYTES": "1048576",
            }
            previous = {key: os.environ.get(key) for key in keys}
            os.environ.update(keys)
            try:
                settings = Settings.from_env()
            finally:
                for key, value in previous.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
        self.assertEqual(settings.update_repo, "iarrom/telegram-mcp")
        self.assertEqual(settings.update_check_interval_seconds, 0)
        self.assertTrue(settings.auto_update)
        self.assertEqual(settings.railway_api_token, "tok")
        self.assertEqual(settings.railway_service_id, "svc")
        self.assertEqual(settings.railway_environment_id, "env")
        self.assertEqual(settings.update_webhook_url, "http://watchtower:8080/v1/update")
        self.assertEqual(settings.update_webhook_token, "hook")
        self.assertEqual(settings.max_download_bytes, 1048576)

    def test_railway_domain_is_the_public_url_when_none_is_configured(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            keys = {
                "TG_API_ID": "1",
                "TG_API_HASH": "hash",
                "MCP_AUTH_TOKEN": "test-token-12345678",
                "DATA_DIR": folder,
                "PUBLIC_BASE_URL": "",
                "RAILWAY_PUBLIC_DOMAIN": "telegram-mcp.up.railway.app",
            }
            previous = {key: os.environ.get(key) for key in keys}
            os.environ.update(keys)
            try:
                settings = Settings.from_env()
            finally:
                for key, value in previous.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
        self.assertEqual(settings.public_base_url, "https://telegram-mcp.up.railway.app")


class QrTests(unittest.TestCase):
    def test_qr_is_a_local_svg(self) -> None:
        svg = qr_svg("tg://login?token=abc")
        self.assertTrue(svg.startswith("<svg"))
        self.assertIn("viewBox=", svg)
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
            update_check_interval_seconds=0,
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
            self.assertEqual(health["version"], __version__)
            self.assertIsNone(health["latest_version"])
            self.assertFalse(health["update_available"])
            self.assertFalse(health["auto_update"])

            root = json.loads(_request(port, "GET", "/"))
            self.assertEqual(root["version"], __version__)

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
                "check_update",
                "update_server",
                "set_auto_update",
                "get_media",
                "transcribe_message",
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
            update_check_interval_seconds=0,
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

    def test_the_homepage_creates_the_key_once(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            settings = Settings(
                api_id=1,
                api_hash="hash",
                session_string="",
                mcp_auth_token="",
                host="127.0.0.1",
                port=9,
                public_base_url="http://127.0.0.1:9",
                webhook_url=None,
                webhook_secret=None,
                rate_limit_per_minute=12,
                min_send_interval_seconds=0,
                data_dir=Path(folder),
                update_check_interval_seconds=0,
            )
            setup = _FakeSetup()
            app = build_app(settings, _FakeTelegram(), setup)
            config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
            server = uvicorn.Server(config)
            thread = threading.Thread(target=server.run, daemon=True)
            thread.start()
            try:
                _wait_until_started(server)
                port = server.servers[0].sockets[0].getsockname()[1]
                before = json.loads(_request(port, "GET", "/api/setup/key"))
                self.assertFalse(before["created"])

                with self.assertRaises(urllib.error.HTTPError) as blocked:
                    _request(port, "GET", "/api/setup/status")
                self.assertEqual(blocked.exception.code, 401)

                created = json.loads(_request(port, "POST", "/api/setup/key", body=b"{}"))
                token = created["token"]
                self.assertGreaterEqual(len(token), 16)
                self.assertEqual((Path(folder) / "auth_token.txt").read_text(encoding="utf-8").strip(), token)
                self.assertEqual((Path(folder) / "auth_token.txt").stat().st_mode & 0o777, 0o600)

                after = json.loads(_request(port, "GET", "/api/setup/key"))
                self.assertTrue(after["created"])
                self.assertNotIn(token, json.dumps(after))

                with self.assertRaises(urllib.error.HTTPError) as repeat:
                    _request(port, "POST", "/api/setup/key", body=b"{}")
                self.assertEqual(repeat.exception.code, 409)

                status = json.loads(_request(port, "GET", "/api/setup/status", token=token))
                self.assertEqual(status["state"], "idle")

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
                raw = _request(port, "POST", "/mcp", body=json.dumps(initialize).encode(), token=token)
                self.assertIn("telegram-mcp", raw)

                with self.assertRaises(urllib.error.HTTPError) as unconfirmed:
                    _request(port, "POST", "/api/setup/key/reset", body=b"{}")
                self.assertEqual(unconfirmed.exception.code, 400)
                self.assertTrue(json.loads(_request(port, "GET", "/api/setup/key"))["created"])

                forgotten = json.loads(
                    _request(port, "POST", "/api/setup/key/reset", body=b'{"confirm":true}')
                )
                self.assertFalse(forgotten["created"])
                self.assertEqual(setup.reset_calls, 1)
                self.assertFalse((Path(folder) / "auth_token.txt").exists())
                with self.assertRaises(urllib.error.HTTPError) as old_token:
                    _request(port, "GET", "/api/setup/status", token=token)
                self.assertEqual(old_token.exception.code, 401)
                with self.assertRaises(urllib.error.HTTPError) as old_mcp:
                    _request(port, "POST", "/mcp", body=json.dumps(initialize).encode(), token=token)
                self.assertEqual(old_mcp.exception.code, 401)

                created_again = json.loads(_request(port, "POST", "/api/setup/key", body=b"{}"))
                self.assertNotEqual(created_again["token"], token)
                again = _request(
                    port,
                    "POST",
                    "/mcp",
                    body=json.dumps(initialize).encode(),
                    token=created_again["token"],
                )
                self.assertIn("telegram-mcp", again)
            finally:
                server.should_exit = True
                thread.join(timeout=5)

    def test_a_railway_variable_keeps_the_key_from_being_forgotten(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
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
                data_dir=Path(folder),
                update_check_interval_seconds=0,
            )
            setup = _FakeSetup()
            app = build_app(settings, _FakeTelegram(), setup)
            config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
            server = uvicorn.Server(config)
            thread = threading.Thread(target=server.run, daemon=True)
            thread.start()
            previous = os.environ.get("MCP_AUTH_TOKEN")
            os.environ["MCP_AUTH_TOKEN"] = "test-token-12345678"
            try:
                _wait_until_started(server)
                port = server.servers[0].sockets[0].getsockname()[1]
                with self.assertRaises(urllib.error.HTTPError) as pinned:
                    _request(port, "POST", "/api/setup/key/reset", body=b'{"confirm":true}')
                self.assertEqual(pinned.exception.code, 409)
                self.assertEqual(setup.reset_calls, 0)
                status = json.loads(_request(port, "GET", "/api/setup/status", token=settings.mcp_auth_token))
                self.assertEqual(status["state"], "idle")
            finally:
                if previous is None:
                    os.environ.pop("MCP_AUTH_TOKEN", None)
                else:
                    os.environ["MCP_AUTH_TOKEN"] = previous
                server.should_exit = True
                thread.join(timeout=5)


class VersionTests(unittest.TestCase):
    def test_tags_and_plain_numbers_compare_as_semantic_versions(self) -> None:
        self.assertEqual(parse_version("v1.2.3"), (1, 2, 3))
        self.assertEqual(parse_version("1.2"), (1, 2, 0))
        self.assertEqual(parse_version("v1.2.3-rc.1"), (1, 2, 3))
        self.assertIsNone(parse_version("latest"))
        self.assertTrue(is_newer("v0.2.0", "0.1.0"))
        self.assertFalse(is_newer("0.1.0", "0.1.0"))
        self.assertFalse(is_newer("0.1.0", "v0.2.0"))
        self.assertFalse(is_newer("not-a-version", "0.1.0"))


class UpdaterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_check_reports_a_newer_release_and_caches_it(self) -> None:
        calls: list[str] = []

        def fetch(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
            calls.append(url)
            return _github_response(url)

        updater = self._updater(fetch)
        first = json.loads(await check_update(updater))
        second = json.loads(await check_update(updater))
        self.assertTrue(first["ok"])
        self.assertEqual(first["mode"], "manual")
        self.assertFalse(first["auto_update"])
        self.assertTrue(first["update_available"])
        self.assertEqual(first["current_version"], "0.1.0")
        self.assertEqual(first["latest_version"], "v0.2.0")
        self.assertEqual(first["commit_sha"], _COMMIT)
        self.assertEqual(first["release_notes"], "Fixes reconnects.")
        self.assertEqual(first["release_url"], "https://github.com/iarrom/telegram-mcp/releases/tag/v0.2.0")
        self.assertEqual(second["latest_version"], "v0.2.0")
        self.assertEqual(
            calls,
            [
                "https://api.github.com/repos/iarrom/telegram-mcp/releases/latest",
                "https://api.github.com/repos/iarrom/telegram-mcp/commits/v0.2.0",
            ],
        )

        forced = json.loads(await check_update(updater, force=True))
        self.assertTrue(forced["update_available"])
        self.assertEqual(len(calls), 4)

    async def test_missing_release_is_not_an_update(self) -> None:
        def fetch(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
            return 404, b'{"message":"Not Found"}'

        result = json.loads(await check_update(self._updater(fetch), force=True))
        self.assertFalse(result["ok"])
        self.assertFalse(result["update_available"])
        self.assertIsNone(result["latest_version"])
        self.assertIn("release", result["error"].lower())

    async def test_manual_update_returns_install_instructions(self) -> None:
        result = json.loads(await update_server(self._updater(_release_fetch)))
        self.assertFalse(result["ok"])
        self.assertEqual(result["mode"], "manual")
        self.assertFalse(result["triggered"])
        self.assertIn("RAILWAY_API_TOKEN", result["message"])
        self.assertIn("docker compose pull", result["message"])
        self.assertIn("ghcr.io/iarrom/telegram-mcp:latest", result["message"])

    async def test_partial_railway_config_names_the_missing_variables(self) -> None:
        updater = self._updater(_release_fetch, railway_token="only-token")
        result = json.loads(await update_server(updater))
        self.assertEqual(result["mode"], "manual")
        self.assertIn("RAILWAY_SERVICE_ID", result["message"])
        self.assertIn("RAILWAY_ENVIRONMENT_ID", result["message"])

    async def test_same_version_does_not_redeploy(self) -> None:
        calls: list[str] = []

        def fetch(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
            calls.append(url)
            return _github_response(url, tag="v0.1.0")

        result = json.loads(await update_server(self._updater(fetch, railway=True)))
        self.assertTrue(result["ok"])
        self.assertFalse(result["triggered"])
        self.assertEqual(result["message"], "Already on the latest release.")
        self.assertTrue(all("api.github.com" in url for url in calls))

    async def test_railway_redeploy_posts_the_service_ids_once(self) -> None:
        posts: list[dict[str, object]] = []

        def fetch(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
            if "api.github.com" in url:
                return _github_response(url)
            self.assertEqual(method, "POST")
            self.assertEqual(url, "https://backboard.railway.com/graphql/v2")
            self.assertEqual(headers.get("Authorization"), "Bearer railway-token")
            posts.append(json.loads(body or b"{}"))
            return 200, b'{"data":{"serviceInstanceDeployV2":"deploy-1"}}'

        updater = self._updater(fetch, railway=True)
        result = json.loads(await update_server(updater))
        self.assertTrue(result["ok"])
        self.assertTrue(result["triggered"])
        self.assertEqual(result["mode"], "railway")
        self.assertEqual(
            posts[0]["variables"],
            {"environmentId": "env-id", "serviceId": "service-id", "commitSha": _COMMIT},
        )
        self.assertIn("serviceInstanceDeployV2", posts[0]["query"])

        again = json.loads(await update_server(updater))
        self.assertTrue(again["ok"])
        self.assertFalse(again["triggered"])
        self.assertEqual(len(posts), 1)

        forced = json.loads(await update_server(updater, force=True))
        self.assertTrue(forced["triggered"])
        self.assertEqual(len(posts), 2)

    async def test_railway_error_is_returned_and_can_be_retried(self) -> None:
        posts = 0

        def fetch(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
            nonlocal posts
            if "api.github.com" in url:
                return _github_response(url)
            posts += 1
            return 200, b'{"errors":[{"message":"Unauthorized"}]}'

        updater = self._updater(fetch, railway=True)
        first = json.loads(await update_server(updater))
        second = json.loads(await update_server(updater))
        self.assertFalse(first["ok"])
        self.assertFalse(first["triggered"])
        self.assertIn("Unauthorized", first["message"])
        self.assertFalse(second["triggered"])
        self.assertEqual(posts, 2)

    async def test_webhook_posts_the_bearer_token(self) -> None:
        seen: dict[str, object] = {}

        def fetch(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
            if "api.github.com" in url:
                return _github_response(url)
            seen["method"] = method
            seen["url"] = url
            seen["auth"] = headers.get("Authorization")
            seen["body"] = body
            return 204, b""

        updater = self._updater(fetch, webhook="http://watchtower:8080/v1/update", webhook_token="hook-secret")
        result = json.loads(await update_server(updater))
        self.assertTrue(result["ok"])
        self.assertTrue(result["triggered"])
        self.assertEqual(result["mode"], "webhook")
        self.assertEqual(seen["method"], "POST")
        self.assertEqual(seen["url"], "http://watchtower:8080/v1/update")
        self.assertEqual(seen["auth"], "Bearer hook-secret")
        self.assertEqual(seen["body"], b"{}")

    async def test_railway_wins_when_a_webhook_is_also_configured(self) -> None:
        def fetch(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
            if "api.github.com" in url:
                return _github_response(url)
            self.assertIn("backboard.railway.com", url)
            return 200, b'{"data":{"serviceInstanceDeployV2":"deploy-1"}}'

        updater = self._updater(fetch, railway=True, webhook="http://watchtower:8080/v1/update")
        result = json.loads(await update_server(updater))
        self.assertEqual(result["mode"], "railway")
        self.assertTrue(result["triggered"])

    async def test_bad_webhook_url_stays_manual(self) -> None:
        updater = self._updater(_release_fetch, webhook="file:///tmp/secret")
        result = json.loads(await update_server(updater))
        self.assertEqual(result["mode"], "manual")
        self.assertIn("UPDATE_WEBHOOK_URL", result["message"])

    async def test_auto_update_loop_triggers_the_webhook_once(self) -> None:
        posts: list[str] = []

        def fetch(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
            if "api.github.com" in url:
                return _github_response(url)
            posts.append(url)
            return 200, b""

        updater = self._updater(
            fetch,
            webhook="http://watchtower:8080/v1/update",
            webhook_token="hook-secret",
            auto_update=True,
            check_interval_seconds=3600,
        )
        await updater.start()
        try:
            for _ in range(50):
                if posts:
                    break
                await asyncio.sleep(0.02)
        finally:
            await updater.stop()
        self.assertEqual(posts, ["http://watchtower:8080/v1/update"])

    def test_auto_update_choice_survives_a_restart(self) -> None:
        first = self._updater(_release_fetch, auto_update=False)
        enabled = json.loads(set_auto_update(first, True))
        self.assertTrue(enabled["ok"])
        self.assertTrue(enabled["auto_update"])

        second = self._updater(_release_fetch, auto_update=False)
        self.assertTrue(second.auto_update)
        set_auto_update(second, False)

        third = self._updater(_release_fetch, auto_update=True)
        self.assertFalse(third.auto_update)

    def _updater(
        self,
        fetch,
        *,
        railway: bool = False,
        railway_token: str | None = None,
        webhook: str | None = None,
        webhook_token: str | None = None,
        auto_update: bool = False,
        check_interval_seconds: int = 0,
    ) -> Updater:
        return Updater(
            current_version="0.1.0",
            repo="iarrom/telegram-mcp",
            data_dir=self.data_dir,
            check_interval_seconds=check_interval_seconds,
            auto_update=auto_update,
            railway_api_token="railway-token" if railway else railway_token,
            railway_service_id="service-id" if railway else None,
            railway_environment_id="env-id" if railway else None,
            update_webhook_url=webhook,
            update_webhook_token=webhook_token,
            fetch=fetch,
        )


_COMMIT = "0123456789abcdef0123456789abcdef01234567"


def _github_response(url: str, tag: str = "v0.2.0", notes: str = "Fixes reconnects.") -> tuple[int, bytes]:
    if url.endswith("/releases/latest"):
        return 200, _release_body(tag, notes)
    if "/commits/" in url:
        return 200, json.dumps({"sha": _COMMIT}).encode()
    raise AssertionError(url)


def _release_body(tag: str = "v0.2.0", notes: str = "Fixes reconnects.") -> bytes:
    return json.dumps(
        {
            "tag_name": tag,
            "html_url": f"https://github.com/iarrom/telegram-mcp/releases/tag/{tag}",
            "body": notes,
            "published_at": "2026-12-02T00:00:00Z",
        }
    ).encode()


def _release_fetch(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
    return _github_response(url)


class MediaTests(unittest.IsolatedAsyncioTestCase):
    async def test_messages_describe_voice_video_notes_audio_and_photos(self) -> None:
        voice = _media_message(message_id=1, kind="voice", duration=12, size=1200, mime="audio/ogg", text="")
        video_note = _media_message(
            message_id=2,
            kind="video_note",
            duration=25.4,
            size=50_000,
            mime="video/mp4",
            text="",
            extra_kinds=("video",),
        )
        audio = _media_message(
            message_id=3,
            kind="audio",
            duration=180,
            size=3_000_000,
            mime="audio/mpeg",
            name="Song.mp3",
            text="",
        )
        photo = _media_message(message_id=4, kind="photo", size=8000, mime="image/jpeg", text="")
        plain = _media_message(message_id=5, kind=None, text="hello")
        service = _FakeTelegram()
        service.client = _MediaClient([voice, video_note, audio, photo, plain])

        result = json.loads(await get_messages(service, "Ada", limit=10))
        self.assertTrue(result["ok"])
        by_id = {item["id"]: item for item in result["messages"]}

        self.assertEqual(by_id[1]["media"]["kind"], "voice")
        self.assertEqual(by_id[1]["media"]["duration"], 12)
        self.assertEqual(by_id[1]["media"]["mime_type"], "audio/ogg")
        self.assertEqual(by_id[1]["media"]["file_size"], 1200)
        self.assertEqual(by_id[1]["media"]["filename"], "voice.ogg")
        self.assertTrue(by_id[1]["has_media"])

        self.assertEqual(by_id[2]["media"]["kind"], "video_note")
        self.assertEqual(by_id[2]["media"]["duration"], 25)
        self.assertEqual(by_id[2]["media"]["filename"], "video_note.mp4")

        self.assertEqual(by_id[3]["media"]["kind"], "audio")
        self.assertEqual(by_id[3]["media"]["filename"], "Song.mp3")
        self.assertEqual(by_id[3]["media"]["duration"], 180)

        self.assertEqual(by_id[4]["media"]["kind"], "photo")
        self.assertEqual(by_id[4]["media"]["filename"], "photo.jpg")
        self.assertIsNone(by_id[4]["media"]["duration"])

        self.assertFalse(by_id[5]["has_media"])
        self.assertIsNone(by_id[5]["media"])

        webpage = _media_message(message_id=6, kind="photo", text="https://example.com")
        webpage.media = type("MessageMediaWebPage", (), {})()
        self.assertIsNone(describe_media(webpage))

    async def test_get_messages_paginates_through_entire_chat(self) -> None:
        # Telethon yields newest first
        all_msgs = [_media_message(message_id=i, kind=None, text=f"m{i}") for i in range(5, 0, -1)]
        service = _FakeTelegram()
        service.client = _MediaClient(all_msgs)

        page1 = json.loads(await get_messages(service, "Ada", limit=2))
        self.assertTrue(page1["ok"])
        self.assertEqual([m["id"] for m in page1["messages"]], [4, 5])
        self.assertTrue(page1["has_more"])
        self.assertEqual(page1["next_before_id"], 4)

        page2 = json.loads(await get_messages(service, "Ada", limit=2, before_id=page1["next_before_id"]))
        self.assertEqual([m["id"] for m in page2["messages"]], [2, 3])
        self.assertTrue(page2["has_more"])
        self.assertEqual(page2["next_before_id"], 2)

        page3 = json.loads(await get_messages(service, "Ada", limit=2, before_id=page2["next_before_id"]))
        self.assertEqual([m["id"] for m in page3["messages"]], [1])
        self.assertFalse(page3["has_more"])
        self.assertIsNone(page3["next_before_id"])

        filtered = json.loads(await get_messages(service, "Ada", limit=10, after_id=3))
        self.assertEqual([m["id"] for m in filtered["messages"]], [4, 5])
        self.assertFalse(filtered["has_more"])

        bad = json.loads(await get_messages(service, "Ada", before_id=0))
        self.assertFalse(bad["ok"])

    async def test_dialog_preview_marks_voice_and_video_notes(self) -> None:
        voice = _media_message(message_id=1, kind="voice", duration=12, text="")
        note = _media_message(message_id=2, kind="video_note", duration=25, text="")
        spoken = _media_message(message_id=3, kind="voice", duration=4, text="caption stays")
        service = _FakeTelegram()
        service.client = _DialogClient(
            [
                _Dialog(voice),
                _Dialog(note),
                _Dialog(spoken),
            ]
        )
        result = json.loads(await list_dialogs(service, limit=10))
        previews = [item["last_message"] for item in result["dialogs"]]
        self.assertEqual(previews, ["[voice 12s]", "[video_note 25s]", "caption stays"])

    async def test_get_media_returns_a_link_or_base64_and_rejects_oversized_files(self) -> None:
        payload = b"voice-bytes"
        voice = _media_message(message_id=7, kind="voice", duration=3, size=len(payload), mime="audio/ogg", data=payload)
        huge = _media_message(message_id=8, kind="video_note", duration=40, size=30 * 1024 * 1024, mime="video/mp4")
        unknown = _media_message(message_id=9, kind="voice", duration=1, size=None, mime="audio/ogg", data=b"12345")
        plain = _media_message(message_id=10, kind=None, text="just text")
        service = _FakeTelegram()
        service.max_download_bytes = 20 * 1024 * 1024
        client = _MediaClient([voice, huge, unknown, plain])
        service.client = client
        store = MediaStore(ttl_seconds=300)

        linked = json.loads(await get_media(service, store, "https://tg.example", "Ada", 7))
        self.assertTrue(linked["ok"])
        self.assertEqual(linked["kind"], "voice")
        self.assertEqual(linked["duration"], 3)
        self.assertEqual(linked["expires_in"], 300)
        self.assertTrue(linked["download_url"].startswith("https://tg.example/media/"))
        self.assertEqual(client.downloads, 0)

        encoded = json.loads(await get_media(service, store, "https://tg.example", "Ada", 7, format="base64"))
        self.assertTrue(encoded["ok"])
        self.assertEqual(base64.b64decode(encoded["data_base64"]), payload)
        self.assertEqual(encoded["file_size"], len(payload))
        self.assertNotIn("download_url", encoded)
        self.assertEqual(client.downloads, 1)

        too_big = json.loads(await get_media(service, store, "https://tg.example", "Ada", 8))
        self.assertFalse(too_big["ok"])
        self.assertIn("20 MB", too_big["error"])
        self.assertEqual(client.downloads, 1)

        missing = json.loads(await get_media(service, store, "https://tg.example", "Ada", 99))
        self.assertFalse(missing["ok"])
        self.assertIn("not found", missing["error"])

        no_media = json.loads(await get_media(service, store, "https://tg.example", "Ada", 10))
        self.assertFalse(no_media["ok"])
        self.assertIn("no media", no_media["error"])

        bad_format = json.loads(await get_media(service, store, "https://tg.example", "Ada", 7, format="file"))
        self.assertFalse(bad_format["ok"])

        from src import tools as telegram_tools

        previous_limit = telegram_tools.MAX_BASE64_BYTES
        telegram_tools.MAX_BASE64_BYTES = 4
        try:
            oversized = json.loads(
                await get_media(service, store, "https://tg.example", "Ada", 9, format="base64")
            )
        finally:
            telegram_tools.MAX_BASE64_BYTES = previous_limit
        self.assertFalse(oversized["ok"])
        self.assertIn("base64", oversized["error"])

    async def test_transcribe_message_waits_reports_pending_and_explains_premium(self) -> None:
        from telethon.errors import PremiumAccountRequiredError, RPCError

        from src import tools as telegram_tools

        voice = _media_message(message_id=7, kind="voice", duration=3, mime="audio/ogg", text="")
        photo = _media_message(message_id=8, kind="photo", mime="image/jpeg", text="")
        service = _FakeTelegram()
        client = _MediaClient([voice, photo])
        service.client = client
        previous_delay = telegram_tools._TRANSCRIBE_DELAY
        previous_attempts = telegram_tools._TRANSCRIBE_ATTEMPTS
        telegram_tools._TRANSCRIBE_DELAY = 0
        telegram_tools._TRANSCRIBE_ATTEMPTS = 3
        try:
            client.script = [
                _Transcript(text="", pending=True, transcription_id=4),
                _Transcript(text="привет", pending=False, transcription_id=4),
            ]
            ready = json.loads(await transcribe_message(service, "Ada", 7))
            self.assertTrue(ready["ok"])
            self.assertEqual(ready["text"], "привет")
            self.assertFalse(ready["pending"])
            self.assertEqual(ready["transcription_id"], 4)
            self.assertEqual(ready["kind"], "voice")
            self.assertEqual(len(client.requests), 2)
            self.assertEqual(type(client.requests[0]).__name__, "TranscribeAudioRequest")
            self.assertEqual(client.requests[0].msg_id, 7)

            client.requests.clear()
            client.script = [_Transcript(text="", pending=True, transcription_id=9)]
            pending = json.loads(await transcribe_message(service, "Ada", 7))
            self.assertTrue(pending["ok"])
            self.assertTrue(pending["pending"])
            self.assertEqual(pending["transcription_id"], 9)
            self.assertEqual(len(client.requests), 3)

            client.requests.clear()
            client.script = [PremiumAccountRequiredError(None)]
            premium = json.loads(await transcribe_message(service, "Ada", 7))
            self.assertFalse(premium["ok"])
            self.assertIn("get_media", premium["error"])
            self.assertEqual(len(client.requests), 1)

            client.requests.clear()
            client.script = [RPCError(None, "TRANSCRIPTION_FAILED", 400)]
            failed = json.loads(await transcribe_message(service, "Ada", 7))
            self.assertFalse(failed["ok"])
            self.assertIn("get_media", failed["error"])

            client.requests.clear()
            client.script = []
            not_audio = json.loads(await transcribe_message(service, "Ada", 8))
            self.assertFalse(not_audio["ok"])
            self.assertIn("voice", not_audio["error"])
            self.assertEqual(client.requests, [])
        finally:
            telegram_tools._TRANSCRIBE_DELAY = previous_delay
            telegram_tools._TRANSCRIBE_ATTEMPTS = previous_attempts


class MediaHttpTests(unittest.TestCase):
    def test_media_link_downloads_until_it_expires(self) -> None:
        payload = b"voice-bytes"
        message = _media_message(
            message_id=7,
            kind="voice",
            duration=3,
            size=len(payload),
            mime="audio/ogg",
            data=payload,
        )
        service = _FakeTelegram()
        service.max_download_bytes = 1024 * 1024
        service.client = _MediaClient(message)
        store = MediaStore(ttl_seconds=300)
        with tempfile.TemporaryDirectory() as folder:
            static_dir = Path(folder) / "static"
            static_dir.mkdir()
            (static_dir / "index.html").write_text("home", encoding="utf-8")
            settings = _settings(public_base_url="http://127.0.0.1:9")
            app = build_app(settings, service, static_dir=static_dir, media_store=store)
            config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
            server = uvicorn.Server(config)
            thread = threading.Thread(target=server.run, daemon=True)
            thread.start()
            try:
                _wait_until_started(server)
                port = server.servers[0].sockets[0].getsockname()[1]
                linked = json.loads(asyncio.run(get_media(service, store, settings.public_base_url, "Ada", 7)))
                self.assertTrue(linked["ok"])
                path = "/media/" + linked["download_url"].rstrip("/").split("/")[-1]

                status, headers, body = _request_full(port, "GET", path)
                self.assertEqual(status, 200)
                self.assertEqual(body, payload)
                self.assertEqual(headers["content-type"], "audio/ogg")
                self.assertIn("no-store", headers["cache-control"])
                self.assertIn("voice.ogg", headers["content-disposition"])

                status, headers, body = _request_full(port, "GET", path)
                self.assertEqual(status, 200)
                self.assertEqual(body, payload)

                token = path.rsplit("/", 1)[-1]
                store._items[token].expires_at = 0
                with self.assertRaises(urllib.error.HTTPError) as expired:
                    _request(port, "GET", path)
                self.assertEqual(expired.exception.code, 404)

                with self.assertRaises(urllib.error.HTTPError) as missing:
                    _request(port, "GET", "/media/missing-ticket")
                self.assertEqual(missing.exception.code, 404)
            finally:
                server.should_exit = True
                thread.join(timeout=5)


class _FakeSetup:
    def __init__(self) -> None:
        self.reset_calls = 0

    async def status(self) -> dict[str, str]:
        return {"state": "idle", "detail": "", "qr_svg": ""}

    async def start(self) -> dict[str, str]:
        return {"state": "pending", "detail": "", "qr_svg": "<svg></svg>"}

    async def submit_password(self, password: str) -> dict[str, str]:
        return {"state": "connected", "detail": "", "qr_svg": ""}

    async def reset(self) -> dict[str, str]:
        self.reset_calls += 1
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


class _FileInfo:
    def __init__(self, mime_type: str | None, duration: float | None, size: int | None, name: str | None) -> None:
        self.mime_type = mime_type
        self.duration = duration
        self.size = size
        self.name = name


class _Transcript:
    def __init__(self, text: str, pending: bool, transcription_id: int) -> None:
        self.text = text
        self.pending = pending
        self.transcription_id = transcription_id


class _Dialog:
    def __init__(self, message: object) -> None:
        self.message = message
        self.entity = "Ada"
        self.unread_count = 0
        self.pinned = False
        self.name = "Ada"


class _DialogClient:
    def __init__(self, dialogs: list[_Dialog]) -> None:
        self._dialogs = dialogs

    async def iter_dialogs(self, limit: int | None = None):
        bounded = self._dialogs if limit is None else self._dialogs[:limit]
        for dialog in bounded:
            yield dialog


class _MediaClient:
    def __init__(self, messages: object) -> None:
        items = messages if isinstance(messages, list) else [messages]
        self.messages = list(items)
        self.by_id = {message.id: message for message in self.messages}
        self.downloads = 0
        self.requests: list[object] = []
        self.script: list[object] = []

    async def iter_messages(
        self,
        entity: object,
        limit: int | None = None,
        search: str | None = None,
        offset_id: int = 0,
        min_id: int = 0,
    ):
        del entity, search
        filtered = [
            m
            for m in self.messages
            if (not offset_id or m.id < offset_id) and (not min_id or m.id > min_id)
        ]
        bounded = filtered if limit is None else filtered[:limit]
        for message in bounded:
            yield message

    async def get_messages(self, entity: object, ids: int | None = None):
        del entity
        return self.by_id.get(ids)

    async def download_media(self, message: object, file: object = None, progress_callback=None):
        del file
        self.downloads += 1
        data = message.data
        if progress_callback is not None:
            progress_callback(len(data), len(data))
        return data

    async def get_input_entity(self, entity: object) -> object:
        return entity

    async def __call__(self, request: object) -> object:
        self.requests.append(request)
        if not self.script:
            raise AssertionError("unexpected telegram call")
        item = self.script[0]
        if len(self.script) > 1:
            self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def _media_message(
    *,
    message_id: int,
    kind: str | None,
    duration: float | None = None,
    size: int | None = 100,
    mime: str | None = None,
    name: str | None = None,
    text: str = "",
    data: bytes = b"bytes",
    extra_kinds: tuple[str, ...] = (),
) -> object:
    flags = {attr: None for attr in ("voice", "video_note", "audio", "video", "photo", "sticker", "document")}
    if kind:
        flags[kind] = object()
    for extra in extra_kinds:
        flags[extra] = object()
    return SimpleNamespace(
        id=message_id,
        date=None,
        message=text,
        out=False,
        sender_id=5,
        sender=None,
        reply_to=None,
        media=object() if kind else None,
        file=_FileInfo(mime, duration, size, name) if kind else None,
        data=data,
        **flags,
    )


def _settings(public_base_url: str = "http://127.0.0.1:9") -> Settings:
    return Settings(
        api_id=1,
        api_hash="hash",
        session_string="session",
        mcp_auth_token="test-token-12345678",
        host="127.0.0.1",
        port=9,
        public_base_url=public_base_url,
        webhook_url=None,
        webhook_secret=None,
        rate_limit_per_minute=12,
        min_send_interval_seconds=0,
        data_dir=Path("."),
        update_check_interval_seconds=0,
    )


def _wait_until_started(server: uvicorn.Server) -> None:
    for _ in range(100):
        if server.started:
            return
        threading.Event().wait(0.05)
    raise TimeoutError("server did not start")


def _request(port: int, method: str, path: str, body: bytes | None = None, token: str | None = None) -> str:
    _status, _headers, payload = _request_full(port, method, path, body=body, token=token)
    return payload.decode()


def _request_full(
    port: int,
    method: str,
    path: str,
    body: bytes | None = None,
    token: str | None = None,
) -> tuple[int, dict[str, str], bytes]:
    headers = {"Accept": "application/json, text/event-stream"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=5) as response:
        payload = response.read()
        header_map = {key.lower(): value for key, value in response.headers.items()}
        return response.status, header_map, payload


if __name__ == "__main__":
    unittest.main()
