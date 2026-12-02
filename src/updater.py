"""Check GitHub Releases and trigger a redeploy.

Railway redeploys through its GraphQL API. A Docker host redeploys through an
HTTP hook such as Watchtower. With neither configured, the update tools report
the exact command instead of pretending to install anything.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal
from urllib.parse import quote, urlparse

from src.config import Settings
from src.version import __version__, is_newer, parse_version

logger = logging.getLogger(__name__)

DeployMode = Literal["railway", "webhook", "manual"]
Fetch = Callable[[str, str, dict[str, str], bytes | None], tuple[int, bytes]]

_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_RAILWAY_URL = "https://backboard.railway.com/graphql/v2"
# Redeploy rebuilds the commit already on the service. DeployV2 with the tag's
# commit is what actually installs the release.
_RAILWAY_QUERY = """
mutation($environmentId: String!, $serviceId: String!, $commitSha: String!) {
  serviceInstanceDeployV2(environmentId: $environmentId, serviceId: $serviceId, commitSha: $commitSha)
}
""".strip()
_NOTES_LIMIT = 1500


@dataclass(frozen=True)
class UpdateInfo:
    current_version: str
    latest_version: str | None
    update_available: bool
    release_url: str | None
    release_notes: str | None
    published_at: str | None
    checked_at: str | None
    commit_sha: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class UpdateAction:
    ok: bool
    mode: DeployMode
    triggered: bool
    message: str
    current_version: str
    latest_version: str | None
    error: str | None = None


def urllib_fetch(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


class Updater:
    def __init__(
        self,
        *,
        current_version: str,
        repo: str,
        data_dir: Path,
        check_interval_seconds: int,
        auto_update: bool,
        railway_api_token: str | None,
        railway_service_id: str | None,
        railway_environment_id: str | None,
        update_webhook_url: str | None,
        update_webhook_token: str | None,
        cache_ttl_seconds: float = 300,
        fetch: Fetch | None = None,
    ) -> None:
        self.current_version = current_version
        self.repo = repo.strip()
        self.data_dir = data_dir
        self.check_interval_seconds = max(0, check_interval_seconds)
        self.auto_update = auto_update
        self.railway_api_token = railway_api_token or None
        self.railway_service_id = railway_service_id or None
        self.railway_environment_id = railway_environment_id or None
        self.update_webhook_token = update_webhook_token or None
        self.cache_ttl_seconds = cache_ttl_seconds
        self.fetch = fetch or urllib_fetch
        self.repo_error = "" if _REPO.fullmatch(self.repo) else "UPDATE_REPO must look like owner/name."
        self.update_webhook_url, self.webhook_error = _clean_webhook(update_webhook_url)
        self._cache: UpdateInfo | None = None
        self._cache_at = 0.0
        self._triggered_version: str | None = None
        self._lock = asyncio.Lock()
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._load_state()

    @classmethod
    def from_settings(cls, settings: Settings, fetch: Fetch | None = None) -> Updater:
        return cls(
            current_version=__version__,
            repo=settings.update_repo,
            data_dir=settings.data_dir,
            check_interval_seconds=settings.update_check_interval_seconds,
            auto_update=settings.auto_update,
            railway_api_token=settings.railway_api_token,
            railway_service_id=settings.railway_service_id,
            railway_environment_id=settings.railway_environment_id,
            update_webhook_url=settings.update_webhook_url,
            update_webhook_token=settings.update_webhook_token,
            fetch=fetch,
        )

    @property
    def mode(self) -> DeployMode:
        if self._railway_ready:
            return "railway"
        if self.update_webhook_url:
            return "webhook"
        return "manual"

    @property
    def _railway_ready(self) -> bool:
        return bool(self.railway_api_token and self.railway_service_id and self.railway_environment_id)

    @property
    def state_path(self) -> Path:
        return self.data_dir / "updater.json"

    def cached(self) -> UpdateInfo:
        if self._cache is not None:
            return self._cache
        return UpdateInfo(
            current_version=self.current_version,
            latest_version=None,
            update_available=False,
            release_url=None,
            release_notes=None,
            published_at=None,
            checked_at=None,
            commit_sha=None,
        )

    def set_auto_update(self, enabled: bool) -> None:
        self.auto_update = enabled
        self._write_state()

    async def start(self) -> None:
        if self.check_interval_seconds <= 0 or self._task is not None:
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        task = self._task
        if task is None:
            return
        self._stop.set()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        self._task = None

    async def check_for_update(self, force: bool = False) -> UpdateInfo:
        async with self._lock:
            return await self._check(force)

    async def apply_update(self, force: bool = False) -> UpdateAction:
        async with self._lock:
            info = await self._check(force=True)
            if info.latest_version is None:
                message = info.error or "Update check failed."
                return self._action(False, False, message, info, error=message)
            if not info.update_available and not force:
                return self._action(True, False, "Already on the latest release.", info)
            if self.mode == "manual":
                message = self._manual_message()
                return self._action(False, False, message, info, error=message)
            if self.mode == "railway" and not info.commit_sha:
                message = f"Could not resolve {info.latest_version} to a commit, so Railway was not deployed."
                return self._action(False, False, message, info, error=message)
            if not force and info.latest_version == self._triggered_version:
                return self._action(
                    True,
                    False,
                    f"Redeploy for {info.latest_version} was already requested. "
                    "The running version changes after the new build replaces this process.",
                    info,
                )
            try:
                message = await asyncio.to_thread(self._dispatch, info)
            except RuntimeError as exc:
                logger.warning("update trigger failed: %s", exc)
                text = str(exc)
                return self._action(False, False, text, info, error=text)
            except Exception as exc:
                logger.exception("update trigger failed")
                text = f"{type(exc).__name__}: {exc}"
                return self._action(False, False, text, info, error=text)
            self._triggered_version = info.latest_version
            try:
                self._write_state()
            except OSError:
                logger.warning("could not save updater state", exc_info=True)
            return self._action(True, True, message, info)

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("update check failed")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.check_interval_seconds)
            except TimeoutError:
                continue

    async def _tick(self) -> None:
        if self.auto_update:
            action = await self.apply_update(force=False)
            if action.triggered:
                logger.info("auto update triggered: %s", action.message)
            elif not action.ok:
                logger.warning("auto update skipped: %s", action.message)
            return
        await self.check_for_update(force=True)

    async def _check(self, force: bool) -> UpdateInfo:
        if not force and self._cache is not None and time.monotonic() - self._cache_at < self.cache_ttl_seconds:
            return self._cache
        if self.repo_error:
            info = self._failed(self.repo_error)
        else:
            try:
                info = await asyncio.to_thread(self._load_latest)
            except Exception as exc:
                info = self._failed(f"GitHub releases API request failed: {exc}")
        self._cache = info
        self._cache_at = time.monotonic()
        return info

    def _load_latest(self) -> UpdateInfo:
        status, body = self.fetch(
            "GET",
            f"https://api.github.com/repos/{self.repo}/releases/latest",
            _github_headers(),
            None,
        )
        info = self._parse_release(status, body)
        if info.latest_version is None:
            return info
        return replace(info, commit_sha=self._commit_sha(info.latest_version))

    def _parse_release(self, status: int, body: bytes) -> UpdateInfo:
        checked_at = _now()
        if status == 404:
            return self._failed("No GitHub release has been published yet.", checked_at)
        if status != 200:
            detail = body.decode("utf-8", errors="replace")[:300]
            return self._failed(f"GitHub releases API returned HTTP {status}: {detail}", checked_at)
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            return self._failed("GitHub releases API returned invalid JSON.", checked_at)
        if not isinstance(payload, dict):
            return self._failed("GitHub releases API returned an unexpected payload.", checked_at)
        tag = payload.get("tag_name")
        if not isinstance(tag, str) or parse_version(tag) is None:
            return self._failed("Latest GitHub release has no semantic version tag.", checked_at)
        return UpdateInfo(
            current_version=self.current_version,
            latest_version=tag,
            update_available=is_newer(tag, self.current_version),
            release_url=_text(payload.get("html_url")),
            release_notes=_notes(payload.get("body")),
            published_at=_text(payload.get("published_at")),
            checked_at=checked_at,
            commit_sha=None,
        )

    def _commit_sha(self, tag: str) -> str | None:
        status, body = self.fetch(
            "GET",
            f"https://api.github.com/repos/{self.repo}/commits/{quote(tag, safe='')}",
            _github_headers(),
            None,
        )
        if status != 200:
            return None
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            return None
        sha = payload.get("sha") if isinstance(payload, dict) else None
        if isinstance(sha, str) and re.fullmatch(r"[0-9a-fA-F]{40}", sha):
            return sha
        return None

    def _dispatch(self, info: UpdateInfo) -> str:
        if self.mode == "railway":
            return self._redeploy_railway(info)
        if self.mode == "webhook":
            return self._call_webhook()
        raise RuntimeError(self._manual_message())

    def _redeploy_railway(self, info: UpdateInfo) -> str:
        if not info.commit_sha:
            raise RuntimeError(f"Could not resolve {info.latest_version} to a commit, so Railway was not deployed.")
        status, body = self.fetch(
            "POST",
            _RAILWAY_URL,
            {
                "Authorization": f"Bearer {self.railway_api_token}",
                "Content-Type": "application/json",
                "User-Agent": "telegram-mcp",
            },
            json.dumps(
                {
                    "query": _RAILWAY_QUERY,
                    "variables": {
                        "environmentId": self.railway_environment_id,
                        "serviceId": self.railway_service_id,
                        "commitSha": info.commit_sha,
                    },
                }
            ).encode(),
        )
        detail = body.decode("utf-8", errors="replace")[:300]
        if status != 200:
            raise RuntimeError(f"Railway API returned HTTP {status}: {detail}")
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise RuntimeError("Railway API returned invalid JSON.") from exc
        errors = payload.get("errors") if isinstance(payload, dict) else None
        if errors:
            message = "Railway API error"
            if isinstance(errors, list) and errors and isinstance(errors[0], dict):
                message = str(errors[0].get("message") or message)
            raise RuntimeError(message)
        data = payload.get("data") if isinstance(payload, dict) else None
        deployed = data.get("serviceInstanceDeployV2") if isinstance(data, dict) else None
        if not isinstance(deployed, str) or not deployed.strip():
            raise RuntimeError("Railway did not confirm the deploy.")
        short = (info.commit_sha or "")[:7]
        return f"Railway is deploying {info.latest_version} ({short}). This process comes back when that build is live."

    def _call_webhook(self) -> str:
        headers = {"Content-Type": "application/json", "User-Agent": "telegram-mcp"}
        if self.update_webhook_token:
            headers["Authorization"] = f"Bearer {self.update_webhook_token}"
        status, body = self.fetch("POST", self.update_webhook_url or "", headers, b"{}")
        if status < 200 or status >= 300:
            detail = body.decode("utf-8", errors="replace")[:300]
            raise RuntimeError(f"Update webhook returned HTTP {status}: {detail}")
        return "Update hook accepted. The host should pull the new image and restart this process."

    def _manual_message(self) -> str:
        image = f"ghcr.io/{self.repo.lower()}:latest" if not self.repo_error else "ghcr.io/<owner>/<repo>:latest"
        parts = [self._railway_hint(), f"Docker: set UPDATE_WEBHOOK_URL to a Watchtower HTTP API (POST /v1/update), or run `docker compose pull && docker compose up -d` for {image}."]
        if self.webhook_error:
            parts.append(self.webhook_error)
        return " ".join(parts)

    def _railway_hint(self) -> str:
        required = {
            "RAILWAY_API_TOKEN": self.railway_api_token,
            "RAILWAY_SERVICE_ID": self.railway_service_id,
            "RAILWAY_ENVIRONMENT_ID": self.railway_environment_id,
        }
        missing = [name for name, value in required.items() if not value]
        if missing and len(missing) < len(required):
            return f"Railway redeploy is incomplete, still missing {', '.join(missing)}."
        return "Railway redeploy needs RAILWAY_API_TOKEN, RAILWAY_SERVICE_ID, and RAILWAY_ENVIRONMENT_ID."

    def _failed(self, error: str, checked_at: str | None = None) -> UpdateInfo:
        return UpdateInfo(
            current_version=self.current_version,
            latest_version=None,
            update_available=False,
            release_url=None,
            release_notes=None,
            published_at=None,
            checked_at=checked_at if checked_at is not None else _now(),
            commit_sha=None,
            error=error,
        )

    def _action(
        self,
        ok: bool,
        triggered: bool,
        message: str,
        info: UpdateInfo,
        error: str | None = None,
    ) -> UpdateAction:
        return UpdateAction(
            ok=ok,
            mode=self.mode,
            triggered=triggered,
            message=message,
            current_version=info.current_version,
            latest_version=info.latest_version,
            error=error,
        )

    def _load_state(self) -> None:
        if not self.state_path.is_file():
            return
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(payload, dict):
            return
        if "auto_update" in payload:
            self.auto_update = bool(payload["auto_update"])
        triggered = payload.get("triggered_version")
        if isinstance(triggered, str) and triggered:
            self._triggered_version = triggered

    def _write_state(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        temporary = self.state_path.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps(
                {"auto_update": self.auto_update, "triggered_version": self._triggered_version},
            ),
            encoding="utf-8",
        )
        temporary.replace(self.state_path)


def _github_headers() -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "User-Agent": "telegram-mcp",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _clean_webhook(url: str | None) -> tuple[str | None, str]:
    if not url:
        return None, ""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None, "UPDATE_WEBHOOK_URL must be an http(s) URL."
    return url, ""


def _notes(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if len(text) <= _NOTES_LIMIT:
        return text
        return text[: _NOTES_LIMIT - 3].rstrip() + "..."


def _text(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value
    return None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def info_payload(info: UpdateInfo, *, mode: DeployMode, auto_update: bool) -> dict[str, Any]:
    return {"ok": info.error is None, "mode": mode, "auto_update": auto_update, **asdict(info)}
