"""Unit and HTTP checks that do not contact Telegram."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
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
from src.tools import check_update, list_dialogs, send_file, send_message, set_auto_update, update_server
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
