"""Tests for scoped incremental monitoring reads and POST /monitor/changes."""

from __future__ import annotations

import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from mcp.server.fastmcp import FastMCP
from starlette.testclient import TestClient
from telethon import types

from config import HttpConfig, MonitorHttpConfig, MonitorSourceBinding
from http_server import create_http_app
from monitor_reader import read_monitor_changes


BASE_TIME = datetime(2026, 6, 1, 8, 0, tzinfo=timezone.utc)
CHANNEL_RAW_ID = 1234567890
CHAT_ID = -1001234567890
PEER = types.PeerChannel(CHANNEL_RAW_ID)


def make_channel(*, username: str | None = None, noforwards: bool = False):
    return types.Channel(
        id=CHANNEL_RAW_ID,
        title="Sample Group",
        photo=types.ChatPhotoEmpty(),
        date=BASE_TIME,
        username=username,
        noforwards=noforwards,
    )


def make_msg(
    msg_id: int,
    text: str = "",
    *,
    date: datetime | None = None,
    sender_name: str = "Alice",
    peer_id=PEER,
    topic_id: int | None = None,
    reply_to_id: int | None = None,
    media=None,
    noforwards: bool = False,
    ttl_period: int | None = None,
):
    reply_to = None
    if topic_id is not None or reply_to_id is not None:
        reply_to = SimpleNamespace(
            forum_topic=topic_id is not None,
            reply_to_top_id=topic_id,
            reply_to_msg_id=reply_to_id if reply_to_id is not None else topic_id,
            reply_to_peer_id=None,
            story_id=None,
        )
    return SimpleNamespace(
        id=msg_id,
        text=text,
        message=text,
        date=date or (BASE_TIME + timedelta(minutes=msg_id)),
        sender=SimpleNamespace(first_name=sender_name, title=None),
        sender_id=999,
        peer_id=peer_id,
        chat_id=CHAT_ID if peer_id == PEER else -1009999999,
        reply_to=reply_to,
        media=media,
        noforwards=noforwards,
        ttl_period=ttl_period,
    )


class FakeTelethonClient:
    def __init__(self, chat, messages: list, parents: dict[int, object] | None = None):
        self.chat = chat
        self.messages = sorted(messages, key=lambda m: m.id)
        self.parents = parents or {m.id: m for m in self.messages}
        self.get_entity = AsyncMock(return_value=chat)
        self.send_read_acknowledge = AsyncMock(return_value=True)
        self.get_messages_calls: list = []

    async def iter_messages(self, entity, *, min_id=0, reverse=False, limit=None, reply_to=None):
        rows = [m for m in self.messages if m.id > min_id]
        if reply_to is not None:
            rows = [
                m for m in rows
                if getattr(getattr(m, "reply_to", None), "reply_to_top_id", None) == reply_to
                or getattr(getattr(m, "reply_to", None), "reply_to_msg_id", None) == reply_to
            ]
        if not reverse:
            rows = list(reversed(rows))
        if limit is not None:
            rows = rows[:limit]
        for row in rows:
            yield row

    async def get_messages(self, entity, ids):
        self.get_messages_calls.append(list(ids))
        return [self.parents.get(mid) for mid in ids]


class MonitorReaderTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.binding = MonitorSourceBinding(
            alias="source_a",
            chat_id=CHAT_ID,
            include_location=True,
            include_media=True,
            include_replies=True,
            source_version="v1",
        )

    async def test_head_mode_returns_latest_id_without_items(self):
        msgs = [make_msg(10, "old"), make_msg(42, "newest")]
        client = FakeTelethonClient(make_channel(), msgs)
        page = await read_monitor_changes(client, self.binding, mode="head")
        self.assertEqual(page["scanned_through"], 42)
        self.assertEqual(page["items"], [])
        self.assertFalse(page["has_more"])
        self.assertEqual(page["source_version"], "v1")

    async def test_pagination_across_250_messages_with_id_gaps_and_no_sender(self):
        # 250 messages with gaps (even IDs 2..500)
        msgs = [make_msg(i * 2, f"msg-{i}", sender_name=f"User{i}") for i in range(1, 251)]
        client = FakeTelethonClient(make_channel(username="sample_group"), msgs)

        collected: list[dict] = []
        cursor = 0
        pages = 0
        while True:
            page = await read_monitor_changes(
                client, self.binding, mode="changes", after_id=cursor, limit=50
            )
            pages += 1
            collected.extend(page["items"])
            cursor = page["scanned_through"]
            if not page["has_more"]:
                break

        self.assertEqual(pages, 5)
        self.assertEqual(len(collected), 250)
        self.assertEqual([m["message_id"] for m in collected], [i * 2 for i in range(1, 251)])
        self.assertEqual(cursor, 500)
        for item in collected[:3]:
            self.assertNotIn("sender", item)
            self.assertEqual(item["link"], f"https://t.me/sample_group/{item['message_id']}")

    async def test_protected_chat_rejected_and_restricted_messages_skipped(self):
        protected = FakeTelethonClient(make_channel(noforwards=True), [make_msg(1, "secret")])
        with self.assertRaises(PermissionError):
            await read_monitor_changes(protected, self.binding, mode="changes")

        expiring_media = SimpleNamespace(ttl_seconds=10)
        msgs = [
            make_msg(1, "hidden-1", noforwards=True),
            make_msg(2, "hidden-2", ttl_period=60),
            make_msg(3, "hidden-3", media=expiring_media),
            make_msg(4, "public-ok"),
        ]
        client = FakeTelethonClient(make_channel(), msgs)
        page = await read_monitor_changes(client, self.binding, mode="changes", after_id=0, limit=10)
        self.assertEqual([m["message_id"] for m in page["items"]], [4])
        self.assertEqual(page["skipped_count"], 3)
        self.assertEqual(page["scanned_through"], 4)
        self.assertEqual(page["items"][0]["link"], f"https://t.me/c/{CHANNEL_RAW_ID}/4")

        # When allow_protected=True, noforwards text is readable while TTL/expiring still skipped
        allow_binding = MonitorSourceBinding(
            alias="source_b", chat_id=CHAT_ID, allow_protected=True, source_version="v1"
        )
        prot_client = FakeTelethonClient(make_channel(noforwards=True), msgs)
        prot_page = await read_monitor_changes(
            prot_client, allow_binding, mode="changes", after_id=0, limit=10
        )
        self.assertEqual([m["message_id"] for m in prot_page["items"]], [1, 4])
        self.assertEqual(prot_page["skipped_count"], 2)

    async def test_since_cutoff_skips_off_hours_and_paginates_past_limit(self):
        # 5 off-hours messages + 2 in-hours messages with limit=3
        cutoff = BASE_TIME + timedelta(hours=7)
        msgs = [
            make_msg(1, "night-1", date=cutoff - timedelta(minutes=50)),
            make_msg(2, "night-2", date=cutoff - timedelta(minutes=40)),
            make_msg(3, "night-3", date=cutoff - timedelta(minutes=30)),
            make_msg(4, "night-4", date=cutoff - timedelta(minutes=20)),
            make_msg(5, "night-5", date=cutoff - timedelta(minutes=1)),
            make_msg(6, "morning-1", date=cutoff),
            make_msg(7, "morning-2", date=cutoff + timedelta(minutes=5)),
        ]
        client = FakeTelethonClient(make_channel(), msgs)

        page1 = await read_monitor_changes(
            client, self.binding, mode="changes", after_id=0, limit=3, since=cutoff
        )
        self.assertEqual(page1["items"], [])
        self.assertEqual(page1["skipped_count"], 3)
        self.assertEqual(page1["scanned_through"], 3)
        self.assertTrue(page1["has_more"])

        page2 = await read_monitor_changes(
            client, self.binding, mode="changes", after_id=page1["scanned_through"], limit=3, since=cutoff
        )
        self.assertEqual([m["message_id"] for m in page2["items"]], [6])
        self.assertEqual(page2["skipped_count"], 2)
        self.assertEqual(page2["scanned_through"], 6)
        self.assertTrue(page2["has_more"])

        page3 = await read_monitor_changes(
            client, self.binding, mode="changes", after_id=page2["scanned_through"], limit=3, since=cutoff
        )
        self.assertEqual([m["message_id"] for m in page3["items"]], [7])
        self.assertFalse(page3["has_more"])

    async def test_replies_filter_restricted_wrong_topic_and_off_window_parents(self):
        cutoff = BASE_TIME + timedelta(hours=1)
        parents = {
            10: make_msg(10, "allowed parent", date=cutoff, sender_name="Bob"),
            11: make_msg(11, "secret parent", date=cutoff, noforwards=True),
            12: make_msg(12, "night parent", date=cutoff - timedelta(minutes=10)),
            13: make_msg(13, "other topic", date=cutoff, topic_id=99),
        }
        msgs = [
            make_msg(20, "reply ok", date=cutoff + timedelta(minutes=1), reply_to_id=10),
            make_msg(21, "reply secret", date=cutoff + timedelta(minutes=2), reply_to_id=11),
            make_msg(22, "reply night", date=cutoff + timedelta(minutes=3), reply_to_id=12),
            make_msg(23, "reply topic", date=cutoff + timedelta(minutes=4), reply_to_id=13),
        ]
        client = FakeTelethonClient(make_channel(), msgs, parents=parents)
        page = await read_monitor_changes(
            client, self.binding, mode="changes", after_id=15, limit=10, since=cutoff
        )
        by_id = {m["message_id"]: m for m in page["items"]}
        self.assertEqual(by_id[20]["reply"]["text"], "allowed parent")
        self.assertNotIn("sender", by_id[20]["reply"])
        self.assertNotIn("reply", by_id[21])
        self.assertNotIn("reply", by_id[22])
        self.assertNotIn("reply", by_id[23])

    async def test_byte_budget_pauses_before_overflow_and_truncates_oversized_single(self):
        msgs = [
            make_msg(1, "A" * 1500),
            make_msg(2, "B" * 1500),
            make_msg(3, "C" * 5000),
        ]
        client = FakeTelethonClient(make_channel(), msgs)
        p1 = await read_monitor_changes(
            client, self.binding, mode="changes", after_id=0, limit=10, max_response_bytes=2200
        )
        self.assertEqual([m["message_id"] for m in p1["items"]], [1])
        self.assertEqual(p1["scanned_through"], 1)
        self.assertTrue(p1["has_more"])

        p2 = await read_monitor_changes(
            client, self.binding, mode="changes", after_id=1, limit=10, max_response_bytes=2200
        )
        self.assertEqual([m["message_id"] for m in p2["items"]], [2])
        self.assertEqual(p2["scanned_through"], 2)
        self.assertTrue(p2["has_more"])

        p3 = await read_monitor_changes(
            client, self.binding, mode="changes", after_id=2, limit=10, max_response_bytes=2200
        )
        self.assertEqual([m["message_id"] for m in p3["items"]], [3])
        self.assertTrue(p3["items"][0]["truncated"])
        self.assertLess(len(p3["items"][0]["text"]), 5000)
        self.assertFalse(p3["has_more"])


class FakeLeaseManager:
    def __init__(self, client):
        self.client = client
        self.lease_calls = 0

    @asynccontextmanager
    async def lease(self):
        self.lease_calls += 1
        yield self.client

    async def close(self):
        pass


class MonitorHttpEndpointTest(unittest.TestCase):
    def _build_app(self, monitor_config: MonitorHttpConfig | None):
        @asynccontextmanager
        async def lifespan(_server):
            yield None

        mcp = FastMCP("test-monitor-http", lifespan=lifespan)
        client = FakeTelethonClient(
            make_channel(),
            [make_msg(10, "Bridge maintenance notice near north gate")],
        )
        manager = FakeLeaseManager(client)
        cfg = HttpConfig(
            host="0.0.0.0",
            port=8000,
            auth_token="m" * 32,
            allowed_hosts=["testserver", "testserver:*"],
            allowed_origins=["https://allowed.example"],
            idle_timeout=0,
            max_concurrency=1,
            allow_export=False,
            max_digest_sources=50,
            max_messages_limit=200,
            max_response_chars=140000,
            monitor=monitor_config,
        )
        return create_http_app(mcp, cfg, manager), manager

    def test_disabled_by_default_returns_404(self):
        app, manager = self._build_app(None)
        with TestClient(app) as client:
            resp = client.post(
                "/monitor/changes",
                headers={"host": "testserver", "content-type": "application/json"},
                json={"alias": "source_a"},
            )
            self.assertEqual(resp.status_code, 404)
        self.assertEqual(manager.lease_calls, 0)

    def test_auth_host_origin_and_validation_reject_before_lease(self):
        mon_cfg = MonitorHttpConfig(
            auth_token="k" * 32,
            sources={"source_a": MonitorSourceBinding(alias="source_a", chat_id=CHAT_ID, source_version="v2")},
            max_limit=50,
            max_response_bytes=120_000,
        )
        app, manager = self._build_app(mon_cfg)
        with TestClient(app) as client:
            # Missing token -> 401
            r = client.post("/monitor/changes", headers={"host": "testserver"}, json={"alias": "source_a"})
            self.assertEqual(r.status_code, 401)

            # MCP token must NOT unlock monitor route -> 401
            r = client.post(
                "/monitor/changes",
                headers={"host": "testserver", "authorization": f"Bearer {'m' * 32}"},
                json={"alias": "source_a"},
            )
            self.assertEqual(r.status_code, 401)

            # Monitor token must NOT unlock /mcp -> 401
            r = client.post(
                "/mcp",
                headers={"host": "testserver", "authorization": f"Bearer {'k' * 32}"},
                json={},
            )
            self.assertEqual(r.status_code, 401)

            # Invalid Host -> 421
            r = client.post(
                "/monitor/changes",
                headers={"host": "evil.example", "authorization": f"Bearer {'k' * 32}"},
                json={"alias": "source_a"},
            )
            self.assertEqual(r.status_code, 421)

            # Disallowed Origin -> 403
            r = client.post(
                "/monitor/changes",
                headers={
                    "host": "testserver",
                    "origin": "https://evil.example",
                    "authorization": f"Bearer {'k' * 32}",
                },
                json={"alias": "source_a"},
            )
            self.assertEqual(r.status_code, 403)

            # Unknown alias -> 400
            r = client.post(
                "/monitor/changes",
                headers={"host": "testserver", "authorization": f"Bearer {'k' * 32}"},
                json={"alias": "unknown_chat"},
            )
            self.assertEqual(r.status_code, 400)

            # Source version mismatch -> 409
            r = client.post(
                "/monitor/changes",
                headers={"host": "testserver", "authorization": f"Bearer {'k' * 32}"},
                json={"alias": "source_a", "expected_source_version": "v1"},
            )
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["current_source_version"], "v2")

            # Naive since timestamp -> 400
            r = client.post(
                "/monitor/changes",
                headers={"host": "testserver", "authorization": f"Bearer {'k' * 32}"},
                json={"alias": "source_a", "since": "2026-06-01T08:00:00"},
            )
            self.assertEqual(r.status_code, 400)

            self.assertEqual(manager.lease_calls, 0)

            # Valid request succeeds
            ok = client.post(
                "/monitor/changes",
                headers={"host": "testserver", "authorization": f"Bearer {'k' * 32}"},
                json={"alias": "source_a", "expected_source_version": "v2", "after_id": 0, "limit": 10},
            )
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(ok.headers["cache-control"], "no-store")
            body = ok.json()
            self.assertEqual(body["scanned_through"], 10)
            self.assertEqual(len(body["items"]), 1)
            self.assertNotIn("sender", body["items"][0])
            self.assertEqual(manager.lease_calls, 1)

            # POST /monitor/ack is 403 when mark_read is False (no extra lease!)
            denied_ack = client.post(
                "/monitor/ack",
                headers={"host": "testserver", "authorization": f"Bearer {'k' * 32}"},
                json={"alias": "source_a", "max_id": 10},
            )
            self.assertEqual(denied_ack.status_code, 403)
            self.assertEqual(manager.lease_calls, 1)

    def test_monitor_ack_succeeds_when_enabled(self):
        mon_cfg = MonitorHttpConfig(
            auth_token="k" * 32,
            sources={
                "source_a": MonitorSourceBinding(
                    alias="source_a", chat_id=CHAT_ID, mark_read=True, source_version="v2"
                )
            },
        )
        app, manager = self._build_app(mon_cfg)
        with TestClient(app) as client:
            bad_id = client.post(
                "/monitor/ack",
                headers={"host": "testserver", "authorization": f"Bearer {'k' * 32}"},
                json={"alias": "source_a", "max_id": 0},
            )
            self.assertEqual(bad_id.status_code, 400)
            self.assertEqual(manager.lease_calls, 0)

            ok = client.post(
                "/monitor/ack",
                headers={"host": "testserver", "authorization": f"Bearer {'k' * 32}"},
                json={"alias": "source_a", "max_id": 10, "expected_source_version": "v2"},
            )
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(ok.json()["acked_through"], 10)
            self.assertTrue(ok.json()["success"])
            manager.client.send_read_acknowledge.assert_awaited_once()
            _, kwargs = manager.client.send_read_acknowledge.call_args
            self.assertEqual(kwargs["max_id"], 10)


if __name__ == "__main__":
    unittest.main()
