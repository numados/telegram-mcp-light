"""
Telethon TL objects for Telegram's news feed (`feed.*`), written by hand.

Telethon 1.46.0 speaks API layer 233, and the news feed API first appeared in
layer 236. The constructors below are transcribed from the published schema
(https://github.com/tdlib/td/blob/master/td/generate/scheme/telegram_api.tl)
and registered in Telethon's constructor table at import time, so the server's
replies are decoded by these classes. Only the calls telegram-mcp-light makes
are transcribed:

    feed.getForYou#33b8e5eb    -> feed.forYouFeed#bea16ebd

Once Telethon ships layer 236 or newer, switch to `telethon.tl.functions.feed`
and `telethon.tl.types.feed` and delete this module; the import-time check
raises rather than silently shadowing Telethon's own classes.

Classes follow the shape of Telethon's generated code: `CONSTRUCTOR_ID`,
`SUBCLASS_OF_ID` (CRC32 of the TL result type), `_bytes` to serialize a request
and `from_reader` to decode a result.
"""

import struct

from telethon.tl import alltlobjects
from telethon.tl.tlobject import TLObject, TLRequest
from telethon.tl.types import TypeChat, TypeMessage, TypeUser

# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------


class GetForYouRequest(TLRequest):
    """feed.getForYou: recommended posts for the "For You" news feed."""

    CONSTRUCTOR_ID = 0x33b8e5eb
    SUBCLASS_OF_ID = 0x71eb0cfb  # crc32(b'feed.ForYouFeed')

    def __init__(self, limit: int, query: str | None = None, refresh: bool = False):
        self.limit = limit
        self.query = query
        self.refresh = refresh

    def to_dict(self):
        return {
            "_": "GetForYouRequest",
            "limit": self.limit,
            "query": self.query,
            "refresh": self.refresh,
        }

    def _bytes(self):
        # feed.getForYou flags:# query:flags.0?string refresh:flags.1?true limit:int
        flags = (0x1 if self.query is not None else 0) | (0x2 if self.refresh else 0)
        return b"".join((
            struct.pack("<I", self.CONSTRUCTOR_ID),
            struct.pack("<I", flags),
            b"" if self.query is None else self.serialize_bytes(self.query),
            struct.pack("<i", self.limit),
        ))


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


def _read_vector(reader) -> list:
    """Read a `Vector<T>`: constructor id, item count, then the items."""
    reader.read_int()  # 0x15c4b51c; Telegram always sends the vector header
    return [reader.tgread_object() for _ in range(reader.read_int())]


def _to_dicts(items: list) -> list:
    return [x.to_dict() if isinstance(x, TLObject) else x for x in items]


class FeedItemMessage(TLObject):
    """feedItemMessage: one recommended post."""

    CONSTRUCTOR_ID = 0x7e73b3a5
    SUBCLASS_OF_ID = 0xf9b86d19  # crc32(b'FeedItem')

    def __init__(self, message: TypeMessage):
        self.message = message

    def to_dict(self):
        return {
            "_": "FeedItemMessage",
            "message": self.message.to_dict() if isinstance(self.message, TLObject) else self.message,
        }

    @classmethod
    def from_reader(cls, reader):
        return cls(message=reader.tgread_object())


class FeedItemMessageGroup(TLObject):
    """feedItemMessageGroup: an album shown as one feed card."""

    CONSTRUCTOR_ID = 0x652f4c71
    SUBCLASS_OF_ID = 0xf9b86d19  # crc32(b'FeedItem')

    def __init__(self, messages: list[TypeMessage]):
        self.messages = messages

    def to_dict(self):
        return {"_": "FeedItemMessageGroup", "messages": _to_dicts(self.messages)}

    @classmethod
    def from_reader(cls, reader):
        return cls(messages=_read_vector(reader))


class FeedItemInterestCategories(TLObject):
    """feedItemInterestCategories: a "choose your interests" card; carries no post."""

    CONSTRUCTOR_ID = 0x6be7187b
    SUBCLASS_OF_ID = 0xf9b86d19  # crc32(b'FeedItem')

    def to_dict(self):
        return {"_": "FeedItemInterestCategories"}

    @classmethod
    def from_reader(cls, reader):
        return cls()


class ForYouFeed(TLObject):
    """feed.forYouFeed: the result of feed.getForYou."""

    CONSTRUCTOR_ID = 0xbea16ebd
    SUBCLASS_OF_ID = 0x71eb0cfb  # crc32(b'feed.ForYouFeed')

    def __init__(
        self,
        items: list,
        chats: list[TypeChat],
        users: list[TypeUser],
        recommendation_id: int | None = None,
    ):
        self.items = items
        self.chats = chats
        self.users = users
        self.recommendation_id = recommendation_id

    def to_dict(self):
        return {
            "_": "ForYouFeed",
            "items": _to_dicts(self.items),
            "chats": _to_dicts(self.chats),
            "users": _to_dicts(self.users),
            "recommendation_id": self.recommendation_id,
        }

    @classmethod
    def from_reader(cls, reader):
        # feed.forYouFeed flags:# items:Vector<FeedItem> chats:Vector<Chat>
        #                   users:Vector<User> recommendation_id:flags.0?long
        flags = reader.read_int()
        items = _read_vector(reader)
        chats = _read_vector(reader)
        users = _read_vector(reader)
        recommendation_id = reader.read_long() if flags & 1 else None
        return cls(items=items, chats=chats, users=users, recommendation_id=recommendation_id)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

_FEED_OBJECTS = (
    GetForYouRequest,
    ForYouFeed,
    FeedItemMessage,
    FeedItemMessageGroup,
    FeedItemInterestCategories,
)


def _register() -> None:
    """Make the feed constructors decodable through Telethon's lookup table."""
    for cls in _FEED_OBJECTS:
        known = alltlobjects.tlobjects.get(cls.CONSTRUCTOR_ID)
        if known is not None and known is not cls:
            raise RuntimeError(
                f"Telethon now defines 0x{cls.CONSTRUCTOR_ID:08x} ({known.__name__}) itself: "
                "switch to telethon.tl.functions.feed and delete tl_feed.py"
            )
        alltlobjects.tlobjects[cls.CONSTRUCTOR_ID] = cls


_register()
