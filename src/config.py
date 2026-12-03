"""Environment configuration."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

REQUIRED_ENV = ("TG_API_ID", "TG_API_HASH")


def read_saved_token(data_dir: Path) -> str:
    path = data_dir / "auth_token.txt"
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8").strip()


def read_saved_session(data_dir: Path) -> str:
    path = data_dir / "session.txt"
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8").strip()


def load_dotenv(path: Path | None = None) -> None:
    """Load a local .env without overriding variables that are already set."""
    env_path = path or Path(".env")
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, value)


@dataclass(frozen=True)
class Settings:
    api_id: int
    api_hash: str
    session_string: str
    mcp_auth_token: str
    host: str
    port: int
    public_base_url: str
    webhook_url: str | None
    webhook_secret: str | None
    rate_limit_per_minute: int
    min_send_interval_seconds: float
    data_dir: Path
    max_upload_bytes: int = 20 * 1024 * 1024
    max_download_bytes: int = 20 * 1024 * 1024
    update_repo: str = "iarrom/telegram-mcp"
    update_check_interval_seconds: int = 3600
    auto_update: bool = False
    railway_api_token: str | None = None
    railway_service_id: str | None = None
    railway_environment_id: str | None = None
    update_webhook_url: str | None = None
    update_webhook_token: str | None = None

    @classmethod
    def from_env(cls) -> Settings:
        load_dotenv()
        missing = [name for name in REQUIRED_ENV if not os.environ.get(name, "").strip()]
        if missing:
            raise SystemExit("Missing required environment variables: " + ", ".join(missing))

        data_dir = Path(os.environ.get("DATA_DIR") or "./data")
        token = os.environ.get("MCP_AUTH_TOKEN", "").strip() or read_saved_token(data_dir)
        if token and len(token) < 16:
            raise SystemExit("MCP_AUTH_TOKEN must be at least 16 characters")
        session_string = os.environ.get("TG_SESSION_STRING", "").strip() or read_saved_session(data_dir)

        try:
            api_id = int(os.environ["TG_API_ID"].strip())
        except ValueError as exc:
            raise SystemExit("TG_API_ID must be an integer from my.telegram.org") from exc

        port = int(os.environ.get("PORT") or os.environ.get("MCP_PORT") or "8080")
        public_base_url = _public_base_url(port)
        webhook_url = os.environ.get("WEBHOOK_URL", "").strip() or None
        webhook_secret = os.environ.get("WEBHOOK_SECRET", "").strip() or None
        rate_limit = int(os.environ.get("RATE_LIMIT_PER_MINUTE") or "12")
        min_interval = float(os.environ.get("MIN_SEND_INTERVAL_SECONDS") or "2")
        update_repo = os.environ.get("UPDATE_REPO", "").strip() or "iarrom/telegram-mcp"
        update_interval = int(os.environ.get("UPDATE_CHECK_INTERVAL_SECONDS") or "3600")
        auto_update = os.environ.get("AUTO_UPDATE", "").strip().lower() in {"1", "true", "yes", "on"}
        max_download_bytes = _positive_int("MAX_DOWNLOAD_BYTES", 20 * 1024 * 1024)

        return cls(
            api_id=api_id,
            api_hash=os.environ["TG_API_HASH"].strip(),
            session_string=session_string,
            mcp_auth_token=token,
            host=os.environ.get("MCP_HOST", "0.0.0.0"),
            port=port,
            public_base_url=public_base_url,
            webhook_url=webhook_url,
            webhook_secret=webhook_secret,
            rate_limit_per_minute=max(1, rate_limit),
            min_send_interval_seconds=max(0.0, min_interval),
            data_dir=data_dir,
            max_download_bytes=max_download_bytes,
            update_repo=update_repo,
            update_check_interval_seconds=max(0, update_interval),
            auto_update=auto_update,
            railway_api_token=_optional("RAILWAY_API_TOKEN"),
            railway_service_id=_optional("RAILWAY_SERVICE_ID"),
            railway_environment_id=_optional("RAILWAY_ENVIRONMENT_ID"),
            update_webhook_url=_optional("UPDATE_WEBHOOK_URL"),
            update_webhook_token=_optional("UPDATE_WEBHOOK_TOKEN"),
        )


def _optional(name: str) -> str | None:
    return os.environ.get(name, "").strip() or None


def _public_base_url(port: int) -> str:
    """Address this server is reachable at. Railway already provides its own domain."""
    explicit = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
    if explicit:
        return explicit
    railway_domain = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "").strip().strip("/")
    if railway_domain.startswith(("http://", "https://")):
        return railway_domain.rstrip("/")
    if railway_domain:
        return f"https://{railway_domain}"
    return f"http://127.0.0.1:{port}"


def _positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise SystemExit(f"{name} must be an integer") from exc
    if value <= 0:
        raise SystemExit(f"{name} must be positive")
    return value
