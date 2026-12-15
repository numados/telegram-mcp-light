"""Configuration loading and validation for telegram-mcp-light."""

from __future__ import annotations

import argparse
import hmac
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Literal, Mapping, Sequence


DEFAULT_SESSION_PATH = str(
    Path.home() / ".config" / "telegram-mcp-light" / "session"
)
MIN_AUTH_TOKEN_LENGTH = 32
_ALIAS_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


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
class MonitorSourceBinding:
    alias: str
    chat_id: int
    topic_id: int | None = None
    include_location: bool = True
    include_media: bool = True
    include_replies: bool = True
    mark_read: bool = False
    allow_protected: bool = False
    source_version: str = "1"


@dataclass(frozen=True)
class MonitorHttpConfig:
    auth_token: str
    sources: dict[str, MonitorSourceBinding]
    max_limit: int = 50
    max_response_bytes: int = 120_000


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
    monitor: MonitorHttpConfig | None = None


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


def _validate_ascii_token(raw: str | None, name: str) -> str:
    token = (raw or "").strip()
    if not token:
        raise ValueError(
            f"{name} is required in HTTP mode. Generate one with: "
            "python -c \"import secrets; print(secrets.token_urlsafe(32))\""
        )
    try:
        token.encode("ascii")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{name} must contain only ASCII characters.") from exc
    if len(token) < MIN_AUTH_TOKEN_LENGTH:
        raise ValueError(
            f"{name} must be at least {MIN_AUTH_TOKEN_LENGTH} characters long. "
            "Generate one with: python -c \"import secrets; print(secrets.token_urlsafe(32))\""
        )
    return token


def _parse_monitor_sources(
    raw: str,
    *,
    default_mark_read: bool = False,
    default_allow_protected: bool = False,
) -> dict[str, MonitorSourceBinding]:
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("MCP_MONITOR_SOURCES must be valid JSON.") from exc
    if not isinstance(parsed, dict) or not parsed:
        raise ValueError("MCP_MONITOR_SOURCES must be a non-empty JSON object.")

    sources: dict[str, MonitorSourceBinding] = {}
    for alias, entry in parsed.items():
        if not isinstance(alias, str) or not _ALIAS_PATTERN.match(alias):
            raise ValueError(f"Invalid monitor source alias: {alias!r}")
        if not isinstance(entry, dict):
            raise ValueError(f"Monitor source {alias!r} must be a JSON object.")
        chat_id = entry.get("chat_id")
        if isinstance(chat_id, bool) or not isinstance(chat_id, int) or chat_id == 0:
            raise ValueError(f"Monitor source {alias!r} requires a non-zero integer chat_id.")
        topic_id = entry.get("topic_id")
        if topic_id is not None:
            if isinstance(topic_id, bool) or not isinstance(topic_id, int) or topic_id <= 1:
                raise ValueError(
                    f"Monitor source {alias!r} topic_id must be an integer >= 2 (General topic cannot be isolated)."
                )
        flags: dict[str, bool] = {}
        for flag in ("include_location", "include_media", "include_replies"):
            val = entry.get(flag, True)
            if not isinstance(val, bool):
                raise ValueError(f"Monitor source {alias!r} {flag} must be a boolean.")
            flags[flag] = val
        mark_read = entry.get("mark_read", default_mark_read)
        if not isinstance(mark_read, bool):
            raise ValueError(f"Monitor source {alias!r} mark_read must be a boolean.")
        allow_protected = entry.get("allow_protected", default_allow_protected)
        if not isinstance(allow_protected, bool):
            raise ValueError(f"Monitor source {alias!r} allow_protected must be a boolean.")
        version = entry.get("version", "1")
        if not isinstance(version, str) or not version.strip() or len(version.strip()) > 64:
            raise ValueError(f"Monitor source {alias!r} version must be a non-empty string (<= 64 chars).")
        sources[alias] = MonitorSourceBinding(
            alias=alias,
            chat_id=chat_id,
            topic_id=topic_id,
            include_location=flags["include_location"],
            include_media=flags["include_media"],
            include_replies=flags["include_replies"],
            mark_read=mark_read,
            allow_protected=allow_protected,
            source_version=version.strip(),
        )
    return sources


def _load_monitor_config(
    values: Mapping[str, str], mcp_auth_token: str
) -> MonitorHttpConfig | None:
    raw_token = values.get("MCP_MONITOR_AUTH_TOKEN", "").strip()
    raw_sources = values.get("MCP_MONITOR_SOURCES", "").strip()
    if not raw_token and not raw_sources:
        return None
    if not raw_token or not raw_sources:
        raise ValueError(
            "Both MCP_MONITOR_AUTH_TOKEN and MCP_MONITOR_SOURCES must be set to enable /monitor/changes."
        )
    token = _validate_ascii_token(raw_token, "MCP_MONITOR_AUTH_TOKEN")
    if hmac.compare_digest(token.encode("ascii"), mcp_auth_token.encode("ascii")):
        raise ValueError("MCP_MONITOR_AUTH_TOKEN must differ from MCP_AUTH_TOKEN.")
    default_mark_read = _env_bool(values, "MCP_MONITOR_MARK_READ", False)
    default_allow_protected = _env_bool(values, "MCP_MONITOR_ALLOW_PROTECTED", False)
    sources = _parse_monitor_sources(
        raw_sources,
        default_mark_read=default_mark_read,
        default_allow_protected=default_allow_protected,
    )
    max_limit = _env_int(values, "MCP_MONITOR_MAX_LIMIT", 50, minimum=1)
    if max_limit > 200:
        raise ValueError("MCP_MONITOR_MAX_LIMIT must be at most 200.")
    max_response_bytes = _env_int(values, "MCP_MONITOR_MAX_RESPONSE_BYTES", 120_000, minimum=4096)
    return MonitorHttpConfig(
        auth_token=token,
        sources=sources,
        max_limit=max_limit,
        max_response_bytes=max_response_bytes,
    )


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

    auth_token = _validate_ascii_token(values.get("MCP_AUTH_TOKEN"), "MCP_AUTH_TOKEN")
    monitor_config = _load_monitor_config(values, auth_token)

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
            monitor=monitor_config,
        ),
    )
