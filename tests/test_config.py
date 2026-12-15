import unittest
from pathlib import Path

from config import (
    load_server_config,
    load_telegram_credentials,
    normalize_allowed_hosts,
)


VALID_TOKEN = "a" * 32


class ConfigTest(unittest.TestCase):
    def test_stdio_is_default(self):
        cfg = load_server_config([], {})
        self.assertEqual(cfg.transport, "stdio")
        self.assertIsNone(cfg.http)

    def test_cli_overrides_environment(self):
        cfg = load_server_config(
            ["--transport", "streamable-http", "--host", "127.0.0.1", "--port", "9001"],
            {"MCP_TRANSPORT": "stdio", "HOST": "remote.example", "PORT": "9000", "MCP_AUTH_TOKEN": VALID_TOKEN},
        )
        self.assertEqual((cfg.transport, cfg.http.host, cfg.http.port), ("streamable-http", "127.0.0.1", 9001))

    def test_http_auth_token_fails_closed(self):
        for token in (None, "", "short-token", "a" * 31, "é" + "a" * 31):
            env = {"MCP_TRANSPORT": "streamable-http"}
            if token is not None:
                env["MCP_AUTH_TOKEN"] = token
            with self.subTest(token=token), self.assertRaises(ValueError):
                load_server_config([], env)

    def test_explicit_session_is_required_for_http(self):
        env = {"API_ID": "123", "API_HASH": "hash"}
        with self.assertRaisesRegex(ValueError, "HTTP mode requires SESSION_STRING"):
            load_telegram_credentials(env, require_explicit_session=True)

    def test_credentials_and_default_stdio_session(self):
        creds = load_telegram_credentials({"API_ID": "123", "API_HASH": " hash "})
        self.assertEqual((creds.api_id, creds.api_hash), (123, "hash"))
        self.assertIsNone(creds.session_string)
        self.assertTrue(creds.session_file.endswith(".config/telegram-mcp-light/session"))

    def test_session_string_wins_and_session_file_expands(self):
        creds = load_telegram_credentials({
            "API_ID": "1", "API_HASH": "h", "SESSION_STRING": " value ", "SESSION_FILE": "~/ignored",
        })
        self.assertEqual((creds.session_string, creds.session_file), ("value", None))
        file_creds = load_telegram_credentials({"API_ID": "1", "API_HASH": "h", "SESSION_FILE": "~/session"})
        self.assertEqual(file_creds.session_file, str(Path.home() / "session"))

    def test_allowed_hosts_are_deduplicated_case_normalized_and_ipv6_aware(self):
        self.assertEqual(
            normalize_allowed_hosts([" EXAMPLE.COM ", "example.com:8000", "example.com", "[::1]", "[::1]:8000", ""]),
            ["example.com", "example.com:*", "example.com:8000", "[::1]", "[::1]:*", "[::1]:8000"],
        )

    def test_platform_hosts_are_detected_and_bare_wildcard_rejected(self):
        cfg = load_server_config([], {
            "MCP_TRANSPORT": "streamable-http",
            "MCP_AUTH_TOKEN": VALID_TOKEN,
            "MCP_ALLOWED_HOSTS": "custom.example",
            "RENDER_EXTERNAL_HOSTNAME": "RENDER.EXAMPLE",
            "RAILWAY_PUBLIC_DOMAIN": "railway.example",
            "FLY_APP_NAME": "sample-app",
        })
        for host in ("custom.example", "render.example", "railway.example", "sample-app.fly.dev", "localhost"):
            self.assertIn(host, cfg.http.allowed_hosts)
        with self.assertRaises(ValueError):
            normalize_allowed_hosts(["*"])

    def test_invalid_http_values(self):
        base = {"MCP_TRANSPORT": "streamable-http", "MCP_AUTH_TOKEN": VALID_TOKEN}
        for name, value in (("PORT", "0"), ("PORT", "65536"), ("MCP_MAX_CONCURRENCY", "0"), ("MCP_IDLE_TIMEOUT", "-1"), ("MCP_ALLOW_EXPORT", "maybe")):
            with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                load_server_config([], {**base, name: value})

    def test_monitor_config_disabled_by_default_and_validated(self):
        base = {"MCP_TRANSPORT": "streamable-http", "MCP_AUTH_TOKEN": VALID_TOKEN}
        cfg = load_server_config([], base)
        self.assertIsNone(cfg.http.monitor)

        other_token = "b" * 32
        sources_json = '{"source_a": {"chat_id": -1001234567890, "version": "v1"}}'
        cfg_enabled = load_server_config(
            [],
            {**base, "MCP_MONITOR_AUTH_TOKEN": other_token, "MCP_MONITOR_SOURCES": sources_json},
        )
        self.assertIsNotNone(cfg_enabled.http.monitor)
        self.assertEqual(cfg_enabled.http.monitor.sources["source_a"].chat_id, -1001234567890)
        self.assertEqual(cfg_enabled.http.monitor.sources["source_a"].source_version, "v1")
        self.assertFalse(cfg_enabled.http.monitor.sources["source_a"].mark_read)

        # Global MCP_MONITOR_MARK_READ=1 enables mark_read unless overridden per source
        cfg_ack = load_server_config(
            [],
            {
                **base,
                "MCP_MONITOR_AUTH_TOKEN": other_token,
                "MCP_MONITOR_MARK_READ": "1",
                "MCP_MONITOR_SOURCES": '{"a":{"chat_id":-1001},"b":{"chat_id":-1002,"mark_read":false}}',
            },
        )
        self.assertTrue(cfg_ack.http.monitor.sources["a"].mark_read)
        self.assertFalse(cfg_ack.http.monitor.sources["b"].mark_read)
        self.assertFalse(cfg_ack.http.monitor.sources["a"].allow_protected)

        cfg_prot = load_server_config(
            [],
            {
                **base,
                "MCP_MONITOR_AUTH_TOKEN": other_token,
                "MCP_MONITOR_ALLOW_PROTECTED": "1",
                "MCP_MONITOR_SOURCES": '{"a":{"chat_id":-1001},"b":{"chat_id":-1002,"allow_protected":false}}',
            },
        )
        self.assertTrue(cfg_prot.http.monitor.sources["a"].allow_protected)
        self.assertFalse(cfg_prot.http.monitor.sources["b"].allow_protected)

        # Half-configured fails closed
        with self.assertRaises(ValueError):
            load_server_config([], {**base, "MCP_MONITOR_AUTH_TOKEN": other_token})
        with self.assertRaises(ValueError):
            load_server_config([], {**base, "MCP_MONITOR_SOURCES": sources_json})

        # Same token as MCP_AUTH_TOKEN rejected
        with self.assertRaisesRegex(ValueError, "must differ"):
            load_server_config([], {**base, "MCP_MONITOR_AUTH_TOKEN": VALID_TOKEN, "MCP_MONITOR_SOURCES": sources_json})

        # General topic_id=1 rejected
        with self.assertRaises(ValueError):
            load_server_config(
                [],
                {**base, "MCP_MONITOR_AUTH_TOKEN": other_token, "MCP_MONITOR_SOURCES": '{"s": {"chat_id": -1001, "topic_id": 1}}'},
            )


if __name__ == "__main__":
    unittest.main()
