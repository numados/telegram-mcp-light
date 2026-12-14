"""Offline tests for opt-in message media, location, and reply metadata."""

import unittest
from datetime import datetime, timedelta, timezone

from telethon import types

from helpers import format_message, reply_to_id


DATE = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


def message(message_id=7, *, media=None, reply_to=None, grouped_id=None, text="hello"):
    return types.Message(
        id=message_id,
        peer_id=types.PeerChannel(10),
        date=DATE,
        message=text,
        media=media,
        reply_to=reply_to,
        grouped_id=grouped_id,
    )


class MessageMetadataTest(unittest.TestCase):
    def test_default_shape_is_unchanged_and_forum_top_is_topic(self):
        msg = message(
            reply_to=types.MessageReplyHeader(
                forum_topic=True, reply_to_msg_id=44, reply_to_top_id=40
            )
        )
        self.assertEqual(
            format_message(msg),
            {
                "message_id": 7,
                "sender": None,
                "text": "hello",
                "date": DATE.isoformat(),
                "topic_id": 40,
            },
        )

    def test_native_document_has_safe_metadata_and_same_chat_reply(self):
        document = types.Document(
            id=91,
            access_hash=123,
            file_reference=b"ref",
            date=DATE,
            mime_type="application/pdf",
            size=321,
            dc_id=2,
            attributes=[types.DocumentAttributeFilename("report.pdf")],
        )
        msg = message(
            media=types.MessageMediaDocument(document=document),
            grouped_id=123456789,
            reply_to=types.MessageReplyHeader(reply_to_msg_id=6),
        )
        self.assertEqual(reply_to_id(msg), 6)
        self.assertEqual(
            format_message(msg, include_media=True)["media"],
            {
                "kind": "document",
                "filename": "report.pdf",
                "mime_type": "application/pdf",
                "size": 321,
                "grouped_id": "123456789",
            },
        )
        self.assertEqual(
            format_message(msg, include_media=True)["reply_to_message_id"], 6
        )

    def test_cross_peer_forum_root_and_story_replies_are_not_replies(self):
        cross_peer = message(
            reply_to=types.MessageReplyHeader(
                reply_to_msg_id=6, reply_to_peer_id=types.PeerUser(99)
            )
        )
        forum_root = message(
            reply_to=types.MessageReplyHeader(
                forum_topic=True, reply_to_msg_id=40
            )
        )
        story = message(
            reply_to=types.MessageReplyStoryHeader(
                peer=types.PeerUser(10), story_id=6
            )
        )
        self.assertIsNone(reply_to_id(cross_peer))
        self.assertIsNone(reply_to_id(forum_root))
        self.assertIsNone(reply_to_id(story))

    def test_preview_unknown_and_service_do_not_claim_downloadable_files(self):
        preview = message(
            media=types.MessageMediaWebPage(
                webpage=types.WebPageEmpty(id=88)
            )
        )
        unknown = message(media=types.MessageMediaUnsupported())
        service = types.MessageService(
            id=8,
            peer_id=types.PeerChannel(10),
            date=DATE,
            message="",
            action=types.MessageActionEmpty(),
        )
        self.assertEqual(format_message(preview, include_media=True)["media"], {"kind": "preview"})
        self.assertEqual(format_message(unknown, include_media=True)["media"], {"kind": "unknown"})
        self.assertEqual(format_message(service, include_media=True)["media"], {"kind": "service"})

    def test_largest_static_photo_and_album_id_without_client_or_file_access(self):
        photo = types.Photo(1, 2, b"", DATE, [
            types.PhotoSize("m", 320, 240, 500),
            types.PhotoSizeProgressive("y", 1280, 960, [400, 1600]),
        ], 1)
        msg = message(media=types.MessageMediaPhoto(photo=photo), grouped_id=2**60 + 1)
        row = format_message(msg, include_media=True)
        self.assertEqual(row["media"], {
            "kind": "photo", "size": 1600, "width": 1280, "height": 960,
            "grouped_id": str(2**60 + 1),
        })

    def test_non_forum_thread_is_not_a_forum_topic(self):
        msg = message(reply_to=types.MessageReplyHeader(reply_to_msg_id=2, reply_to_top_id=2))
        row = format_message(msg, include_media=True)
        self.assertIsNone(row["topic_id"])
        self.assertEqual(row["reply_to_message_id"], 2)

    def test_audio_and_video_duration_is_reported_when_known(self):
        document = types.Document(
            id=92,
            access_hash=123,
            file_reference=b"ref",
            date=DATE,
            mime_type="video/mp4",
            size=12,
            dc_id=2,
            attributes=[types.DocumentAttributeVideo(2.5, 640, 480)],
        )
        self.assertEqual(
            format_message(
                message(media=types.MessageMediaDocument(document=document)),
                include_media=True,
            )["media"]["duration_seconds"],
            2.5,
        )

    def test_location_is_separate_and_zero_coordinates_are_preserved(self):
        geo = types.GeoPoint(long=0.0, lat=0.0, access_hash=1)
        msg = message(media=types.MessageMediaGeo(geo=geo), text="at zero")
        formatted = format_message(msg, include_media=True, include_location=True)
        self.assertEqual(formatted["media"], {"kind": "geo"})
        self.assertEqual(
            formatted["location"], {"latitude": 0.0, "longitude": 0.0}
        )

    def test_venue_live_expiry_and_empty_geo(self):
        venue = message(
            media=types.MessageMediaVenue(
                geo=types.GeoPoint(long=2.0, lat=1.0, access_hash=1),
                title="Place",
                address="Street",
                provider="provider",
                venue_id="venue-id",
                venue_type="type",
            )
        )
        self.assertEqual(
            format_message(venue, include_location=True)["location"],
            {
                "latitude": 1.0,
                "longitude": 2.0,
                "venue_name": "Place",
                "venue_address": "Street",
            },
        )

        live = message(
            media=types.MessageMediaGeoLive(
                geo=types.GeoPoint(long=2.0, lat=1.0, access_hash=1),
                period=60,
            )
        )
        self.assertEqual(
            format_message(live, include_location=True)["location"]["live_expiry"],
            (DATE + timedelta(seconds=60)).isoformat(),
        )

        indefinite = message(
            media=types.MessageMediaGeoLive(
                geo=types.GeoPoint(long=2.0, lat=1.0, access_hash=1),
                period=0x7FFFFFFF,
            )
        )
        self.assertEqual(
            format_message(indefinite, include_location=True)["location"]["live_period"],
            0x7FFFFFFF,
        )
        self.assertIsNone(
            format_message(indefinite, include_location=True)["location"]["live_expiry"]
        )
        empty_geo = format_message(
            message(media=types.MessageMediaGeo(types.GeoPointEmpty())),
            include_media=True,
            include_location=True,
        )
        self.assertEqual(empty_geo["media"], {"kind": "geo"})
        self.assertNotIn("location", empty_geo)


if __name__ == "__main__":
    unittest.main()
