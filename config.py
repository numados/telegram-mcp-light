"""Configuration loading and validation for telegram-mcp-light."""

from __future__ import annotations

import argparse
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Literal, Mapping, Sequence


DEFAULT_SESSION_PATH = str(
    Path.home() / ".config" / "telegram-mcp-light" / "session"
)
MIN_AUTH_TOKEN_LENGTH = 32


@dataclass(frozen=True)
class TelegramCredentials:
    api_id: int
    api_hash: str
    session_string: str | None
    session_file: str | None


@dataclass(frozen=True)
class TransferLimits:
    preview: int = 1 << 20
    full: int = 8 << 20
    download: int = 100 << 20
    automatic: int = 5 << 20
    budget: int = 10 << 20
    idle_seconds: int = 10
    total_seconds: int = 45

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> TransferLimits:
        return cls(
            preview=_env_int(env, 'MCP_PREVIEW_BYTES', cls.preview, minimum=1),
            full=_env_int(env, 'MCP_PHOTO_BYTES', cls.full, minimum=1),
            download=_env_int(env, 'MCP_DOWNLOAD_BYTES', cls.download, minimum=1),
            automatic=_env_int(env, 'MCP_AUTO_BYTES', cls.automatic, minimum=0),
            budget=_env_int(env, 'MCP_SESSION_BYTES', cls.budget, minimum=0),
            idle_seconds=_env_int(env, 'MCP_TRANSFER_IDLE_SECONDS', cls.idle_seconds, minimum=1),
            total_seconds=_env_int(env, 'MCP_TRANSFER_SECONDS', cls.total_seconds, minimum=1),
        )


@dataclass(frozen=True)
class HttpConfig:
    host: str
    port: int
    auth_token: str
    allowed_hosts: list[str]
    allowed_origins: list[str]
    idle_timeout: float
    max_concurrency: int
    allow_export: bool
    max_digest_sources: int
    max_messages_limit: int
    max_response_chars: int


@dataclass(frozen=True)
class ServerConfig:
    transport: Literal["stdio", "streamable-http"]
    http: HttpConfig | None = None


def load_telegram_credentials(
    env: Mapping[str, str], *, require_explicit_session: bool = False
) -> TelegramCredentials:
    """Read and validate Telegram credentials without touching the environment."""
    raw_api_id = env.get("API_ID", "").strip()
    if not raw_api_id:
        raise ValueError("API_ID is required and must be a positive integer.")
    try:
        api_id = int(raw_api_id)
    except ValueError as exc:
        raise ValueError("API_ID must be a positive integer.") from exc
    if api_id <= 0:
        raise ValueError("API_ID must be a positive integer.")

    api_hash = env.get("API_HASH", "").strip()
    if not api_hash:
        raise ValueError("API_HASH is required and must be non-empty.")

    session_string = env.get("SESSION_STRING", "").strip()
    if session_string:
        return TelegramCredentials(api_id, api_hash, session_string, None)

    session_file = env.get("SESSION_FILE", "").strip()
    if session_file:
        return TelegramCredentials(api_id, api_hash, None, str(Path(session_file).expanduser()))

    if require_explicit_session:
        raise ValueError(
            "HTTP mode requires SESSION_STRING (recommended for containers) or "
            "explicit SESSION_FILE on persistent storage."
        )

    return TelegramCredentials(api_id, api_hash, None, DEFAULT_SESSION_PATH)


def _has_explicit_port(host: str) -> bool:
    """Return True if host already includes an explicit port suffix."""
    if host.startswith("["):
        closing = host.find("]")
        return closing != -1 and closing + 1 < len(host) and host[closing + 1] == ":"
    return ":" in host


def normalize_allowed_hosts(raw_hosts: Iterable[str]) -> list[str]:
    """Normalize host names for MCP's exact host and port-aware checks."""
    normalized: list[str] = []
    seen: set[str] = set()
    for raw_host in raw_hosts:
        host = raw_host.strip().lower()
        if not host:
            continue
        if host == "*":
            raise ValueError(
                "MCP_ALLOWED_HOSTS must list explicit host names; bare '*' is not supported."
            )
        values = [host] if _has_explicit_port(host) else [host, f"{host}:*"]
        for value in values:
            if value not in seen:
                seen.add(value)
                normalized.append(value)
    return normalized


def _split_values(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [value.strip() for value in raw.split(",") if value.strip()]


def _env_int(env: Mapping[str, str], name: str, default: int, *, minimum: int) -> int:
    raw = env.get(name)
    if raw is None or not raw.strip():
        value = default
    else:
        try:
            value = int(raw.strip())
        except ValueError as exc:
            raise ValueError(f"{name} must be an integer.") from exc
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}.")
    return value


def _env_float(env: Mapping[str, str], name: str, default: float, *, minimum: float) -> float:
    raw = env.get(name)
    if raw is None or not raw.strip():
        value = default
    else:
        try:
            value = float(raw.strip())
        except ValueError as exc:
            raise ValueError(f"{name} must be a number.") from exc
    if not value >= minimum:
        raise ValueError(f"{name} must be at least {minimum}.")
    return value


def _env_bool(env: Mapping[str, str], name: str, default: bool = False) -> bool:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "yes"}:
        return True
    if value in {"0", "false", "no"}:
        return False
    raise ValueError(f"{name} must be one of: 1, 0, true, false, yes, no.")


def load_server_config(
    argv: Sequence[str] | None = None, env: Mapping[str, str] | None = None
) -> ServerConfig:
    """Load CLI/environment configuration, validating HTTP settings when used."""
    values = os.environ if env is None else env
    parser = argparse.ArgumentParser(description="Run telegram-mcp-light")
    parser.add_argument("--transport", choices=("stdio", "streamable-http"))
    parser.add_argument("--host")
    parser.add_argument("--port")
    args = parser.parse_args(argv)

    transport = args.transport or values.get("MCP_TRANSPORT", "stdio").strip() or "stdio"
    if transport not in {"stdio", "streamable-http"}:
        raise ValueError("MCP_TRANSPORT must be 'stdio' or 'streamable-http'.")
    if transport == "stdio":
        return ServerConfig(transport="stdio")

    auth_token = values.get("MCP_AUTH_TOKEN", "").strip()
    if not auth_token:
        raise ValueError(
            "MCP_AUTH_TOKEN is required in HTTP mode. Generate one with: "
            "python -c \"import secrets; print(secrets.token_urlsafe(32))\""
        )
    try:
        auth_token.encode("ascii")
    except UnicodeEncodeError as exc:
        raise ValueError("MCP_AUTH_TOKEN must contain only ASCII characters.") from exc
    if len(auth_token) < MIN_AUTH_TOKEN_LENGTH:
        raise ValueError(
            f"MCP_AUTH_TOKEN must be at least {MIN_AUTH_TOKEN_LENGTH} characters long. "
            "Generate one with: python -c \"import secrets; print(secrets.token_urlsafe(32))\""
        )

    host = args.host or values.get("HOST", "0.0.0.0").strip() or "0.0.0.0"
    raw_port = args.port if args.port is not None else values.get("PORT", "8000")
    if raw_port is None or (args.port is None and not str(raw_port).strip()):
        raw_port = "8000"
    try:
        port = int(raw_port)
    except (TypeError, ValueError) as exc:
        raise ValueError("PORT must be an integer between 1 and 65535.") from exc
    if not 1 <= port <= 65535:
        raise ValueError("PORT must be an integer between 1 and 65535.")

    hosts = _split_values(values.get("MCP_ALLOWED_HOSTS"))
    platform_hosts = (
        values.get("RENDER_EXTERNAL_HOSTNAME"),
        values.get("RAILWAY_PUBLIC_DOMAIN"),
    )
    hosts.extend(value.strip() for value in platform_hosts if value and value.strip())
    fly_name = values.get("FLY_APP_NAME", "").strip()
    if fly_name:
        hosts.append(f"{fly_name}.fly.dev")
    hosts.extend(("127.0.0.1", "localhost"))

    return ServerConfig(
        transport="streamable-http",
        http=HttpConfig(
            host=host,
            port=port,
            auth_token=auth_token,
            allowed_hosts=normalize_allowed_hosts(hosts),
            allowed_origins=_split_values(values.get("MCP_ALLOWED_ORIGINS")),
            idle_timeout=_env_float(values, "MCP_IDLE_TIMEOUT", 180.0, minimum=0),
            max_concurrency=_env_int(values, "MCP_MAX_CONCURRENCY", 4, minimum=1),
            allow_export=_env_bool(values, "MCP_ALLOW_EXPORT", False),
            max_digest_sources=_env_int(values, "MCP_MAX_DIGEST_SOURCES", 50, minimum=1),
            max_messages_limit=_env_int(values, "MCP_MAX_MESSAGES_LIMIT", 200, minimum=1),
            max_response_chars=_env_int(values, "MCP_MAX_RESPONSE_CHARS", 140000, minimum=0),
        ),
    )
