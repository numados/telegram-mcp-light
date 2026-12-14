"""Tests for MCP tools: news feed, tool surface, and Telethon 1.46 compatibility.

The Telegram client is replaced by a fake; wire-format and parsing checks live
in test_tl_feed.py and test_helpers.py.
"""

import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

from telethon import types
from telethon.tl.functions.messages import (
    GetDialogFiltersRequest,
    GetForumTopicsByIDRequest,
    GetForumTopicsRequest,
)
from telethon.tl.types.messages import DialogFilters, ForumTopics

import server
from tl_feed import FeedItemMessage, ForYouFeed, GetForYouRequest

DATE = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
EMPTY_FEED = ForYouFeed(items=[], chats=[], users=[])


class FakeClient:
    """Records requests and answers each with a canned result."""

    def __init__(self, result=None, dialogs=(), entity=None, messages=()):
        self.result = result
        self.dialogs = list(dialogs)
        self.entity = entity
        self.messages = list(messages)
        self.requests = []

    async def __call__(self, request):
        self.requests.append(request)
        return self.result

    async def get_dialogs(self, **kwargs):
        return self.dialogs

    async def get_entity(self, chat_id):
        return self.entity

    async def iter_messages(self, chat_id, **kwargs):
        for msg in self.messages:
            yield msg


def context_for(client):
    return SimpleNamespace(request_context=SimpleNamespace(
        lifespan_context=SimpleNamespace(client=client)))


class ToolSurfaceTest(unittest.IsolatedAsyncioTestCase):
    async def test_registers_message_and_attachment_tools_without_rating_tool(self):
        tools = await server.mcp.list_tools()
        names = {t.name for t in tools}
        self.assertEqual(
            names,
            {
                "get_unread_chats",
                "list_folders",
                "list_topics",
                "get_messages",
                "get_message_photo",
                "download_attachment",
                "mark_as_read",
                "search_history",
                "get_digest",
                "export_messages",
                "get_news_feed",
            },
        )


class GetNewsFeedTest(unittest.IsolatedAsyncioTestCase):
    async def test_passes_arguments_to_get_for_you(self):
        client = FakeClient(result=EMPTY_FEED)
        items = await server.get_news_feed(
            context_for(client), limit=5, query=" AI ", refresh=True)
        (request,) = client.requests
        self.assertIsInstance(request, GetForYouRequest)
        self.assertEqual((request.limit, request.query, request.refresh), (5, "AI", True))
        self.assertEqual(items, [])

    async def test_defaults_and_formatted_items(self):
        msg = types.Message(
            id=7, peer_id=types.PeerChannel(10), date=DATE, message="hello")
        ch = types.Channel(
            id=10, title="News", photo=types.ChatPhotoEmpty(), date=DATE, username="news")
        client = FakeClient(result=ForYouFeed(items=[FeedItemMessage(msg)], chats=[ch], users=[]))

        items = await server.get_news_feed(context_for(client))
        (request,) = client.requests
        self.assertEqual((request.limit, request.query, request.refresh), (20, None, False))
        self.assertEqual(
            items,
            [{
                "chat_id": -1000000000010,
                "channel": "News",
                "message_id": 7,
                "text": "hello",
                "date": DATE.isoformat(),
                "link": "https://t.me/news/7",
            }],
        )

    async def test_accepts_limit_bounds_1_and_200(self):
        for limit in (1, 200):
            with self.subTest(limit=limit):
                client = FakeClient(result=EMPTY_FEED)
                await server.get_news_feed(context_for(client), limit=limit)
                self.assertEqual(client.requests[0].limit, limit)

    async def test_rejects_limit_outside_1_to_200(self):
        for limit in (0, 201):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                await server.get_news_feed(context_for(FakeClient()), limit=limit)

    async def test_rejects_blank_query(self):
        with self.assertRaises(ValueError):
            await server.get_news_feed(context_for(FakeClient()), query="   ")


class Telethon146CompatibilityTest(unittest.IsolatedAsyncioTestCase):
    async def test_list_folders_unwraps_text_with_entities_title(self):
        dialog = SimpleNamespace(
            id=-1000000000010,
            title="Work Chat",
            unread_count=3,
            is_group=True,
            is_channel=False,
            entity=SimpleNamespace(id=10),
        )
        folder = types.DialogFilter(
            id=2,
            title=types.TextWithEntities(text="Work", entities=[]),
            pinned_peers=[],
            include_peers=[types.InputPeerChannel(channel_id=10, access_hash=99)],
            exclude_peers=[],
            emoticon="💼",
        )
        client = FakeClient(result=DialogFilters(filters=[folder]), dialogs=[dialog])

        folders = await server.list_folders(context_for(client))
        self.assertIsInstance(client.requests[0], GetDialogFiltersRequest)
        self.assertEqual(
            folders,
            [{
                "folder_id": 2,
                "title": "Work",
                "emoticon": "💼",
                "chats": [{
                    "chat_id": -1000000000010,
                    "title": "Work Chat",
                    "type": "group",
                    "unread_count": 3,
                }],
            }],
        )

    async def test_list_topics_dispatches_messages_get_forum_topics_with_peer(self):
        forum_entity = types.Channel(
            id=10, title="Forum", photo=types.ChatPhotoEmpty(), date=DATE,
            megagroup=True, forum=True,
        )
        topic = types.ForumTopic(
            id=5, date=DATE, peer=types.PeerChannel(10), title="Announcements",
            icon_color=0, top_message=42, read_inbox_max_id=40, read_outbox_max_id=0,
            unread_count=2, unread_mentions_count=0, unread_reactions_count=0,
            unread_poll_votes_count=0, from_id=types.PeerUser(1),
            notify_settings=types.PeerNotifySettings(),
        )
        top_msg = types.Message(id=42, peer_id=types.PeerChannel(10), date=DATE, message="hi")
        resp = ForumTopics(
            count=1, topics=[topic], messages=[top_msg], chats=[], users=[], pts=1,
        )
        client = FakeClient(result=resp, entity=forum_entity)

        topics = await server.list_topics(context_for(client), chat_id=-1000000000010)
        self.assertIsInstance(client.requests[0], GetForumTopicsRequest)
        self.assertIs(client.requests[0].peer, forum_entity)
        self.assertEqual(
            topics,
            [{
                "topic_id": 5,
                "title": "Announcements",
                "unread_count": 2,
                "last_message_date": DATE.isoformat(),
            }],
        )

    async def test_get_messages_topic_unread_dispatches_messages_get_forum_topics_by_id(self):
        topic = types.ForumTopic(
            id=5, date=DATE, peer=types.PeerChannel(10), title="General",
            icon_color=0, top_message=42, read_inbox_max_id=40, read_outbox_max_id=0,
            unread_count=1, unread_mentions_count=0, unread_reactions_count=0,
            unread_poll_votes_count=0, from_id=types.PeerUser(1),
            notify_settings=types.PeerNotifySettings(),
        )
        unread_msg = SimpleNamespace(
            id=41, sender=SimpleNamespace(first_name="Alice"), sender_id=1,
            text="new", date=DATE,
            reply_to=SimpleNamespace(forum_topic=True, reply_to_msg_id=5),
        )
        read_msg = SimpleNamespace(
            id=40, sender=SimpleNamespace(first_name="Alice"), sender_id=1,
            text="old", date=DATE,
            reply_to=SimpleNamespace(forum_topic=True, reply_to_msg_id=5),
        )
        resp = ForumTopics(count=1, topics=[topic], messages=[], chats=[], users=[], pts=1)
        client = FakeClient(result=resp, messages=[unread_msg, read_msg])

        msgs = await server.get_messages(
            context_for(client), chat_id=-1000000000010, topic_id=5, unread_only=True)
        self.assertIsInstance(client.requests[0], GetForumTopicsByIDRequest)
        self.assertEqual(client.requests[0].peer, -1000000000010)
        self.assertEqual(client.requests[0].topics, [5])
        self.assertEqual([m["message_id"] for m in msgs], [41])
