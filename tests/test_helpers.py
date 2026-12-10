"""Tests for format_news_items: pure formatting of a news feed result."""

import unittest
from datetime import datetime, timezone

from telethon import types

from helpers import format_news_items
from tl_feed import (
    FeedItemInterestCategories,
    FeedItemMessage,
    FeedItemMessageGroup,
    ForYouFeed,
)

DATE = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
ISO_DATE = "2026-12-10T12:00:00+00:00"


def post(msg_id, channel_id, text):
    return types.Message(
        id=msg_id, peer_id=types.PeerChannel(channel_id), date=DATE, message=text)


def channel(channel_id, title, username=None):
    return types.Channel(
        id=channel_id, title=title, photo=types.ChatPhotoEmpty(), date=DATE,
        username=username)


class FormatNewsItemsTest(unittest.TestCase):
    def test_one_item_per_card_in_feed_order(self):
        feed = ForYouFeed(
            items=[
                FeedItemMessage(post(7, 10, "hello")),
                FeedItemInterestCategories(),
                # album listed newest-first: the lowest id still stands for the card
                FeedItemMessageGroup([post(31, 20, "caption"), post(30, 20, "")]),
            ],
            chats=[channel(10, "News", "news"), channel(20, "Private")],
            users=[],
        )
        self.assertEqual(format_news_items(feed), [
            {
                "chat_id": -1000000000010, "channel": "News", "message_id": 7,
                "text": "hello", "date": ISO_DATE, "link": "https://t.me/news/7",
            },
            {
                "chat_id": -1000000000020, "channel": "Private", "message_id": 30,
                "text": "caption", "date": ISO_DATE, "link": "https://t.me/c/20/30",
            },
        ])

    def test_card_without_a_known_chat_still_links(self):
        feed = ForYouFeed(items=[FeedItemMessage(post(3, 99, "text"))], chats=[], users=[])
        item = format_news_items(feed)[0]
        self.assertIsNone(item["channel"])
        self.assertEqual(item["link"], "https://t.me/c/99/3")

    def test_empty_feed(self):
        self.assertEqual(format_news_items(ForYouFeed(items=[], chats=[], users=[])), [])

    def test_collectible_active_username_used_when_primary_username_is_missing(self):
        ch = types.Channel(
            id=42,
            title="Fragment News",
            photo=types.ChatPhotoEmpty(),
            date=DATE,
            username=None,
            usernames=[
                types.Username(username="oldname", editable=False, active=False),
                types.Username(username="fragnews", editable=False, active=True),
            ],
        )
        feed = ForYouFeed(items=[FeedItemMessage(post(5, 42, "hi"))], chats=[ch], users=[])
        self.assertEqual(format_news_items(feed)[0]["link"], "https://t.me/fragnews/5")

    def test_service_message_without_text_attribute_defaults_to_empty_text(self):
        svc = types.MessageService(
            id=9,
            peer_id=types.PeerChannel(10),
            date=DATE,
            action=types.MessageActionEmpty(),
        )
        feed = ForYouFeed(
            items=[FeedItemMessage(svc)],
            chats=[channel(10, "News", "news")],
            users=[],
        )
        self.assertEqual(format_news_items(feed)[0]["text"], "")
