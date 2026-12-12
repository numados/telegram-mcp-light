import asyncio
import unittest
import warnings
from contextlib import asynccontextmanager

from mcp.server.fastmcp import FastMCP
from starlette.testclient import TestClient

from config import HttpConfig
from http_server import BearerAuthMiddleware, create_http_app


class RecordingManager:
    def __init__(self, state):
        self.state = state
        self.closed = False

    async def close(self):
        self.state.append("manager.close")
        self.closed = True


class HttpServerTest(unittest.TestCase):
    def setUp(self):
        self.state = []

        @asynccontextmanager
        async def lifespan(_server):
            self.state.append("mcp.enter")
            try:
                yield None
            finally:
                self.state.append("mcp.exit")

        self.mcp = FastMCP("test-server", lifespan=lifespan)

        @self.mcp.tool()
        async def ping() -> str:
            return "pong"

        self.manager = RecordingManager(self.state)
        self.config = HttpConfig(
            host="0.0.0.0",
            port=8000,
            auth_token="secret",
            allowed_hosts=["testserver", "testserver:*"],
            allowed_origins=[],
            idle_timeout=0,
            max_concurrency=1,
            allow_export=False,
            max_digest_sources=50,
            max_messages_limit=200,
            max_response_chars=140000,
        )
        self.app = create_http_app(self.mcp, self.config, self.manager)

    def test_health_and_bearer_auth(self):
        with TestClient(self.app) as client:
            self.assertEqual(client.get("/healthz").json(), {"status": "ok"})
            self.assertEqual(client.head("/healthz").status_code, 200)
            missing = client.post("/mcp", headers={"host": "testserver"}, json={})
            wrong = client.post(
                "/mcp", headers={"host": "testserver", "authorization": "Bearer wrong"}, json={}
            )
            self.assertEqual(missing.status_code, 401)
            self.assertEqual(wrong.status_code, 401)
            self.assertEqual(missing.headers["www-authenticate"], "Bearer")
            self.assertEqual(missing.headers["cache-control"], "no-store")
            for bypass_path in ("//mcp", "/mcp/../mcp", "/mcp/"):
                resp = client.post(bypass_path, headers={"host": "testserver"}, json={})
                self.assertIn(resp.status_code, (401, 404))

    def test_root_path_and_duplicate_authorization_headers_are_protected(self):
        async def passthrough(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        middleware = BearerAuthMiddleware(passthrough, token="secret")

        async def invoke(path, headers, root_path=""):
            messages = []

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(message):
                messages.append(message)

            scope = {
                "type": "http", "method": "POST", "path": path, "raw_path": path.encode("ascii"),
                "headers": headers, "query_string": b"", "scheme": "http",
                "http_version": "1.1", "server": ("testserver", 80), "client": ("127.0.0.1", 1),
                "root_path": root_path,
            }
            await middleware(scope, receive, send)
            return messages[0]["status"]

        self.assertEqual(
            asyncio.run(invoke("/prefix/mcp", [(b"host", b"testserver")], root_path="/prefix")),
            401,
        )
        self.assertEqual(
            asyncio.run(
                invoke(
                    "/prefix/mcp",
                    [(b"host", b"testserver"), (b"authorization", b"Bearer secret")],
                    root_path="/prefix",
                )
            ),
            200,
        )
        self.assertEqual(
            asyncio.run(
                invoke(
                    "/mcp",
                    [
                        (b"host", b"testserver"),
                        (b"authorization", b"Bearer wrong"),
                        (b"authorization", b"Bearer secret"),
                    ],
                )
            ),
            401,
        )

    def test_reusing_initialized_fastmcp_instance_raises(self):
        with self.assertRaisesRegex(RuntimeError, "cannot reuse"):
            create_http_app(self.mcp, self.config, self.manager)

    def test_options_is_not_rejected_by_bearer_and_host_is_checked(self):
        async def passthrough(scope, receive, send):
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        messages = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            messages.append(message)

        scope = {
            "type": "http", "method": "OPTIONS", "path": "/mcp", "raw_path": b"/mcp",
            "headers": [(b"host", b"testserver")], "query_string": b"", "scheme": "http",
            "http_version": "1.1", "server": ("testserver", 80), "client": ("127.0.0.1", 1),
            "root_path": "",
        }
        asyncio.run(BearerAuthMiddleware(passthrough, token="secret")(scope, receive, send))
        self.assertEqual(messages[0]["status"], 204)

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            with TestClient(self.app) as client:
                denied = client.post(
                    "/mcp",
                    headers={"host": "not-allowed.example", "authorization": "Bearer secret"},
                    json={},
                )
                self.assertEqual(denied.status_code, 421)

    def test_non_ascii_authorization_header_is_unauthorized(self):
        messages = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            messages.append(message)

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "raw_path": b"/mcp",
            "headers": [(b"host", b"testserver"), (b"authorization", b"Bearer \xff")],
            "query_string": b"",
            "scheme": "http",
            "http_version": "1.1",
            "server": ("testserver", 80),
            "client": ("127.0.0.1", 1),
            "root_path": "",
        }
        asyncio.run(self.app(scope, receive, send))
        self.assertEqual(messages[0]["status"], 401)

    def test_mcp_initialize_and_tools_list_and_shutdown_order(self):
        headers = {
            "host": "testserver",
            "authorization": "Bearer secret",
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
        }
        with TestClient(self.app) as client:
            initialize = client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1"},
                    },
                },
            )
            self.assertEqual(initialize.status_code, 200)
            tools = client.post(
                "/mcp",
                headers=headers,
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            self.assertEqual(tools.status_code, 200)
            self.assertIn('"name":"ping"', tools.text)
        self.assertEqual(self.state[-2:], ["mcp.exit", "manager.close"])


if __name__ == "__main__":
    unittest.main()
