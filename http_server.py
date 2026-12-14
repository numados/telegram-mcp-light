"""Streamable HTTP application, authentication, and Uvicorn runner."""

from __future__ import annotations

import hmac
import json
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, AsyncIterator, Callable

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import (
    TransportSecurityMiddleware,
    TransportSecuritySettings,
)
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route, get_route_path

from client_manager import TelethonClientManager
from config import HttpConfig, MonitorHttpConfig
from monitor_reader import read_monitor_changes

_MAX_MONITOR_REQUEST_BYTES = 16_384


def _extract_bearer_token(headers: Any) -> bytes | None:
    """Return the first Bearer token from ASGI raw headers, or None."""
    for name, value in headers:
        if name.lower() == b"authorization":
            if isinstance(value, bytes):
                parts = value.split(None, 1)
                if len(parts) == 2 and parts[0].lower() == b"bearer":
                    return parts[1]
            return None
    return None


def _unauthorized_response() -> JSONResponse:
    return JSONResponse(
        {"error": "Unauthorized"},
        status_code=401,
        headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"},
    )


class BearerAuthMiddleware:
    """Pure ASGI Bearer authentication that preserves streaming responses."""

    def __init__(self, app: Any, *, token: str, protected_path: str = "/mcp") -> None:
        self.app = app
        self._expected = token.encode("ascii")
        self.protected_path = protected_path

    async def __call__(self, scope: dict[str, Any], receive: Callable, send: Callable) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = get_route_path(scope)
        protected = path == self.protected_path or path.startswith(self.protected_path + "/")
        if not protected or scope.get("method") == "OPTIONS":
            await self.app(scope, receive, send)
            return

        provided = _extract_bearer_token(scope.get("headers", []))
        if provided is None or not hmac.compare_digest(provided, self._expected):
            response = _unauthorized_response()
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)


async def healthz(_request: Request) -> Response:
    return JSONResponse({"status": "ok"})


def _parse_iso_datetime(raw: Any) -> datetime | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("since must be an ISO-8601 timestamp string.")
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("since must be a valid ISO-8601 timestamp.") from exc
    if dt.tzinfo is None:
        raise ValueError("since must include an explicit timezone offset or 'Z'.")
    return dt


def _make_monitor_endpoint(
    monitor_config: MonitorHttpConfig,
    security_settings: TransportSecuritySettings,
    manager: TelethonClientManager,
) -> Callable[[Request], Any]:
    expected_token = monitor_config.auth_token.encode("ascii")
    security = TransportSecurityMiddleware(security_settings)

    async def monitor_changes(request: Request) -> Response:
        provided = _extract_bearer_token(request.scope.get("headers", []))
        if provided is None or not hmac.compare_digest(provided, expected_token):
            return _unauthorized_response()

        security_error = await security.validate_request(request, is_post=True)
        if security_error is not None:
            return security_error

        body = await request.body()
        if len(body) > _MAX_MONITOR_REQUEST_BYTES:
            return JSONResponse({"error": "Request body too large"}, status_code=413)
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"error": "Request body must be a JSON object"}, status_code=400)

        alias = payload.get("alias")
        if not isinstance(alias, str) or alias not in monitor_config.sources:
            return JSONResponse({"error": "Unknown or missing source alias"}, status_code=400)
        binding = monitor_config.sources[alias]

        expected_version = payload.get("expected_source_version")
        if expected_version is not None:
            if not isinstance(expected_version, str):
                return JSONResponse({"error": "expected_source_version must be a string"}, status_code=400)
            if expected_version != binding.source_version:
                return JSONResponse(
                    {
                        "error": "source_version_mismatch",
                        "current_source_version": binding.source_version,
                    },
                    status_code=409,
                    headers={"Cache-Control": "no-store"},
                )

        mode = payload.get("mode", "changes")
        if mode not in ("head", "changes"):
            return JSONResponse({"error": "mode must be 'head' or 'changes'"}, status_code=400)

        after_id = payload.get("after_id", 0)
        if isinstance(after_id, bool) or not isinstance(after_id, int) or after_id < 0:
            return JSONResponse({"error": "after_id must be a non-negative integer"}, status_code=400)

        limit = payload.get("limit", monitor_config.max_limit)
        if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= monitor_config.max_limit):
            return JSONResponse(
                {"error": f"limit must be an integer between 1 and {monitor_config.max_limit}"},
                status_code=400,
            )

        try:
            since = _parse_iso_datetime(payload.get("since"))
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        try:
            async with manager.lease() as client:
                result = await read_monitor_changes(
                    client,
                    binding,
                    mode=mode,
                    after_id=after_id,
                    limit=limit,
                    max_response_bytes=monitor_config.max_response_bytes,
                    since=since,
                )
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403, headers={"Cache-Control": "no-store"})
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400, headers={"Cache-Control": "no-store"})

        return JSONResponse(result, status_code=200, headers={"Cache-Control": "no-store"})

    return monitor_changes


def create_http_app(
    mcp_server: FastMCP,
    http_config: HttpConfig,
    manager: TelethonClientManager,
) -> Starlette:
    """Create the outer HTTP app and initialize MCP transport security."""
    if getattr(mcp_server, "_session_manager", None) is not None:
        raise RuntimeError(
            "create_http_app() cannot reuse a FastMCP instance whose Streamable HTTP "
            "session manager has already been initialized."
        )
    security_settings = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(http_config.allowed_hosts),
        allowed_origins=list(http_config.allowed_origins),
    )
    mcp_server.settings.stateless_http = True
    mcp_server.settings.transport_security = security_settings
    mcp_app = mcp_server.streamable_http_app()
    protected_mcp_app = BearerAuthMiddleware(
        mcp_app,
        token=http_config.auth_token,
        protected_path=mcp_server.settings.streamable_http_path,
    )

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        try:
            async with mcp_server.session_manager.run():
                yield
        finally:
            await manager.close()

    routes: list[Any] = [
        Route("/healthz", endpoint=healthz, methods=["GET", "HEAD"]),
    ]
    if http_config.monitor is not None:
        routes.append(
            Route(
                "/monitor/changes",
                endpoint=_make_monitor_endpoint(http_config.monitor, security_settings, manager),
                methods=["POST"],
            )
        )
    routes.append(Mount("/", app=protected_mcp_app))

    return Starlette(routes=routes, lifespan=lifespan)


def run_http_server(
    mcp_server: FastMCP,
    http_config: HttpConfig,
    manager: TelethonClientManager,
) -> None:
    app = create_http_app(mcp_server, http_config, manager)
    uvicorn.run(app, host=http_config.host, port=http_config.port)
