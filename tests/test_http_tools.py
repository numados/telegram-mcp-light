import asyncio
import tempfile
import tomllib
import unittest
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from telethon import types
from telethon.tl.types.messages import ForumTopics

import server
from config import HttpConfig


class LeaseManager:
    def __init__(self, client):
        self.client = client
        self.leases = 0

    @asynccontextmanager
    async def lease(self):
        self.leases += 1
        yield self.client


class FakeClient:
    def __init__(self, dialogs=(), entity=None, result=None, messages=()):
        self.dialogs = list(dialogs)
        self.entity = entity
        self.result = result
        self.messages = list(messages)

    async def __call__(self, _request):
        return self.result

    async def get_dialogs(self, **_kwargs):
        return self.dialogs

    async def get_entity(self, _chat_id):
        return self.entity

    async def iter_messages(self, *_args, **_kwargs):
        for msg in self.messages:
            yield msg


class HttpToolsTest(unittest.IsolatedAsyncioTestCase):
    def context(self, client=None, **overrides):
        config = dict(
            host="0.0.0.0",
            port=8000,
            auth_token="a" * 32,
            allowed_hosts=[],
            allowed_origins=[],
            idle_timeout=0,
            max_concurrency=1,
            allow_export=False,
            max_digest_sources=50,
            max_messages_limit=200,
            max_response_chars=140000,
        )
        config.update(overrides)
        http_config = HttpConfig(**config)
        client = client or FakeClient()
        manager = LeaseManager(client)
        ctx = SimpleNamespace(
            request_context=SimpleNamespace(
                lifespan_context=SimpleNamespace(manager=manager, http_config=http_config)
            )
        )
        return ctx, manager

    async def test_export_is_blocked_before_lease_and_can_be_enabled(self):
        ctx, manager = self.context()
        with self.assertRaisesRegex(ValueError, "export_messages is disabled"):
            await server.export_messages(ctx, 1, date(2026, 1, 1), date(2026, 1, 2))
        self.assertEqual(manager.leases, 0)

        with tempfile.TemporaryDirectory() as temp:
            old_base = server.EXPORT_BASE_DIR
            server.EXPORT_BASE_DIR = Path(temp)
            try:
                ctx, manager = self.context(allow_export=True)
                result = await server.export_messages(ctx, 1, date(2026, 1, 1), date(2026, 1, 2))
                self.assertEqual(result["message_count"], 0)
                self.assertEqual(manager.leases, 1)
            finally:
                server.EXPORT_BASE_DIR = old_base

    async def test_export_rejects_reversed_date_range(self):
        ctx, manager = self.context(allow_export=True)
        with self.assertRaisesRegex(ValueError, "on or before"):
            await server.export_messages(ctx, 1, date(2026, 1, 2), date(2026, 1, 1))
        self.assertEqual(manager.leases, 0)

    async def test_message_limits_and_digest_sources_are_bounded(self):
        ctx, manager = self.context(max_messages_limit=2)
        with self.assertRaises(ValueError):
            await server.get_messages(ctx, 1, limit=0)
        with self.assertRaises(ValueError):
            await server.search_history(ctx, 1, "query", limit=3)
        self.assertEqual(manager.leases, 0)

        ctx, manager = self.context(max_digest_sources=1)
        with self.assertRaises(ValueError):
            await server.get_digest(ctx, sources=[{"chat_id": 1}, {"chat_id": 2}])
        self.assertEqual(manager.leases, 0)

    async def test_digest_forum_expansion_and_auto_discovery_respect_source_cap(self):
        now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        forum_entity = types.Channel(
            id=10, title="Forum", photo=types.ChatPhotoEmpty(), date=now,
            megagroup=True, forum=True,
        )
        topics = [
            types.ForumTopic(
                id=tid, date=now, peer=types.PeerChannel(10), title=f"Topic {tid}",
                icon_color=0, top_message=100, read_inbox_max_id=10, read_outbox_max_id=0,
                unread_count=2, unread_mentions_count=0, unread_reactions_count=0,
                unread_poll_votes_count=0, from_id=types.PeerUser(1),
                notify_settings=types.PeerNotifySettings(),
            )
            for tid in (2, 3)
        ]
        forum_resp = ForumTopics(count=2, topics=topics, messages=[], chats=[], users=[], pts=1)
        ctx, _manager = self.context(
            client=FakeClient(entity=forum_entity, result=forum_resp),
            max_digest_sources=1,
        )
        with self.assertRaisesRegex(ValueError, "expanded forum topics"):
            await server.get_digest(ctx, sources=[{"chat_id": -1000000000010}])

        dialogs = [SimpleNamespace(id=i, unread_count=1) for i in (1, 2)]
        ctx, _manager = self.context(client=FakeClient(dialogs=dialogs), max_digest_sources=1)
        with self.assertRaisesRegex(ValueError, "Unread chats"):
            await server.get_digest(ctx)

    async def test_response_character_cap_accounts_for_mcp_wire_overhead(self):
        ctx, manager = self.context(max_response_chars=1)
        with self.assertRaisesRegex(ValueError, "MCP_MAX_RESPONSE_CHARS"):
            await server.get_unread_chats(ctx)
        self.assertEqual(manager.leases, 1)

        # Compact JSON of 1 message is smaller than the dual MCP (content + structuredContent) payload.
        now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        msg = SimpleNamespace(
            id=1, sender=SimpleNamespace(first_name="Alice"), sender_id=1,
            text="x" * 100, date=now, reply_to=None,
        )
        raw_len = len('[{"message_id": 1, "sender": "Alice", "text": "' + "x" * 100 + '", "date": "' + now.isoformat() + '", "topic_id": null}]')
        ctx, _manager = self.context(
            client=FakeClient(messages=[msg]),
            max_response_chars=raw_len + 20,
        )
        with self.assertRaisesRegex(ValueError, "MCP_MAX_RESPONSE_CHARS"):
            await server.get_messages(ctx, 1, limit=1)

    def test_wheel_includes_top_level_server_modules(self):
        with open("pyproject.toml", "rb") as file:
            project = tomllib.load(file)
        included = set(project["tool"]["hatch"]["build"]["targets"]["wheel"]["only-include"])
        expected = {
            "server.py", "auth.py", "helpers.py", "media.py", "transfers.py", "schema.py", "tl_feed.py",
            "config.py", "client_manager.py", "http_server.py", "attachment_store.py", "attachments.py",
        }
        self.assertTrue(expected.issubset(included))


if __name__ == "__main__":
    unittest.main()
