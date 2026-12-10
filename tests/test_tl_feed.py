"""Wire-format checks for the hand-written news feed constructors (tl_feed.py).

Expected bytes are assembled from the published TL schema (layer 236) with
Telethon's own primitives, independently of tl_feed.py.
"""

import struct
import unittest
from datetime import datetime, timezone

from telethon.extensions.binaryreader import BinaryReader
from telethon.sessions import MemorySession
from telethon.tl import alltlobjects, types
from telethon.tl.tlobject import TLObject

import tl_feed
from tl_feed import (
    FeedItemInterestCategories,
    FeedItemMessage,
    FeedItemMessageGroup,
    ForYouFeed,
    GetForYouRequest,
)

# feed.* constructor ids as published in the TL schema.
GET_FOR_YOU = 0x33B8E5EB
FOR_YOU_FEED = 0xBEA16EBD
ITEM_MESSAGE = 0x7E73B3A5
ITEM_GROUP = 0x652F4C71
ITEM_INTERESTS = 0x6BE7187B
VECTOR = 0x15C4B51C

DATE = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


def int32(value):
    return struct.pack("<i", value)


def uint32(value):
    return struct.pack("<I", value)


def string(value):
    return TLObject.serialize_bytes(value)


def vector(*parts):
    return uint32(VECTOR) + int32(len(parts)) + b"".join(parts)


def post(msg_id, channel_id, text):
    return types.Message(
        id=msg_id, peer_id=types.PeerChannel(channel_id), date=DATE, message=text)


class GetForYouRequestTest(unittest.TestCase):
    def test_bytes_follow_flags_query_limit_layout(self):
        cases = [
            (dict(limit=20), 0b00, None, 20),
            (dict(limit=5, query="AI"), 0b01, "AI", 5),
            (dict(limit=5, refresh=True), 0b10, None, 5),
            (dict(limit=200, query="rust lang", refresh=True), 0b11, "rust lang", 200),
        ]
        for kwargs, flags, query, limit in cases:
            with self.subTest(kwargs=kwargs):
                expected = uint32(GET_FOR_YOU) + uint32(flags)
                if query is not None:
                    expected += string(query)
                expected += int32(limit)
                self.assertEqual(bytes(GetForYouRequest(**kwargs)), expected)

    def test_constructor_id_matches_schema(self):
        self.assertEqual(GetForYouRequest.CONSTRUCTOR_ID, GET_FOR_YOU)

    def test_to_dict_reports_fields(self):
        request = GetForYouRequest(limit=10, query="news", refresh=True)
        self.assertEqual(
            request.to_dict(),
            {"_": "GetForYouRequest", "limit": 10, "query": "news", "refresh": True},
        )


class ForYouFeedTest(unittest.TestCase):
    def payload(self, *items, chats=(), users=(), recommendation_id=None):
        head = uint32(FOR_YOU_FEED) + uint32(1 if recommendation_id is not None else 0)
        tail = b"" if recommendation_id is None else struct.pack("<q", recommendation_id)
        return head + vector(*items) + vector(*chats) + vector(*users) + tail

    def read(self, payload):
        return BinaryReader(payload).tgread_object()

    def test_decodes_every_card_kind(self):
        album = [post(30, 20, ""), post(31, 20, "caption")]
        chat = types.Channel(
            id=10, title="News", photo=types.ChatPhotoEmpty(), date=DATE, username="news")
        payload = self.payload(
            uint32(ITEM_MESSAGE) + bytes(post(7, 10, "hello")),
            uint32(ITEM_GROUP) + vector(*(bytes(m) for m in album)),
            uint32(ITEM_INTERESTS),
            chats=(bytes(chat),),
            users=(bytes(types.User(id=77)),),
            recommendation_id=123456789012,
        )

        feed = self.read(payload)

        self.assertIsInstance(feed, ForYouFeed)
        self.assertEqual(
            [type(card) for card in feed.items],
            [FeedItemMessage, FeedItemMessageGroup, FeedItemInterestCategories],
        )
        self.assertEqual(feed.items[0].message.id, 7)
        self.assertEqual([m.id for m in feed.items[1].messages], [30, 31])
        self.assertEqual([u.id for u in feed.users], [77])
        self.assertEqual(feed.chats[0].username, "news")
        self.assertEqual(feed.recommendation_id, 123456789012)

    def test_recommendation_id_is_optional(self):
        feed = self.read(self.payload(uint32(ITEM_INTERESTS)))
        self.assertIsNone(feed.recommendation_id)
        self.assertIsInstance(feed.items[0], FeedItemInterestCategories)

    def test_decodes_an_empty_feed(self):
        feed = self.read(self.payload())
        self.assertEqual((feed.items, feed.chats, feed.users), ([], [], []))

    def test_telethon_session_caches_entities_from_feed(self):
        chat = types.Channel(
            id=10, title="News", photo=types.ChatPhotoEmpty(), date=DATE,
            access_hash=12345, username="news",
        )
        feed = self.read(self.payload(chats=(bytes(chat),)))
        session = MemorySession()
        session.process_entities(feed)
        entity = session.get_input_entity(-1000000000010)
        self.assertEqual(entity, types.InputPeerChannel(channel_id=10, access_hash=12345))


class RegistrationTest(unittest.TestCase):
    def test_feed_constructors_are_known_to_telethon(self):
        for cls in tl_feed._FEED_OBJECTS:
            with self.subTest(cls=cls.__name__):
                self.assertIs(alltlobjects.tlobjects[cls.CONSTRUCTOR_ID], cls)

    def test_register_refuses_to_shadow_a_class_telethon_ships(self):
        key = ForYouFeed.CONSTRUCTOR_ID
        original = alltlobjects.tlobjects[key]

        class Impostor:
            CONSTRUCTOR_ID = key

        alltlobjects.tlobjects[key] = Impostor
        try:
            with self.assertRaises(RuntimeError):
                tl_feed._register()
        finally:
            alltlobjects.tlobjects[key] = original
        self.assertIs(alltlobjects.tlobjects[key], original)
