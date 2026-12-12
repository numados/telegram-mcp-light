"""Streamable HTTP application, authentication, and Uvicorn runner."""

from __future__ import annotations

import hmac
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Callable

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route, get_route_path

from client_manager import TelethonClientManager
from config import HttpConfig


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

        provided: bytes | None = None
        for name, value in scope.get("headers", []):
            if name.lower() == b"authorization":
                if isinstance(value, bytes):
                    parts = value.split(None, 1)
                    if len(parts) == 2 and parts[0].lower() == b"bearer":
                        provided = parts[1]
                break

        if provided is None or not hmac.compare_digest(provided, self._expected):
            response = JSONResponse(
                {"error": "Unauthorized"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"},
            )
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)


async def healthz(_request: Request) -> Response:
    return JSONResponse({"status": "ok"})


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
    mcp_server.settings.stateless_http = True
    mcp_server.settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(http_config.allowed_hosts),
        allowed_origins=list(http_config.allowed_origins),
    )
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

    return Starlette(
        routes=[
            Route("/healthz", endpoint=healthz, methods=["GET", "HEAD"]),
            Mount("/", app=protected_mcp_app),
        ],
        lifespan=lifespan,
    )


def run_http_server(
    mcp_server: FastMCP,
    http_config: HttpConfig,
    manager: TelethonClientManager,
) -> None:
    app = create_http_app(mcp_server, http_config, manager)
    uvicorn.run(app, host=http_config.host, port=http_config.port)
