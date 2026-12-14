import csv
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon import types, utils

import server
from tests.test_http_tools import FakeClient
from tests.test_tools import context_for as context


NOW = datetime(2026, 1, 2, 3, tzinfo=timezone.utc)
PEER = types.PeerChannel(42)
CHAT = utils.get_peer_id(PEER)


def message(mid, *, parent=None, topic=None, peer=PEER):
    reply = None
    if parent is not None:
        reply = types.MessageReplyHeader(
            reply_to_msg_id=parent, forum_topic=topic is not None, reply_to_top_id=topic,
        )
    return types.Message(
        id=mid, peer_id=peer, date=NOW, message='', reply_to=reply,
        media=types.MessageMediaGeo(types.GeoPoint(long=2.5, lat=0.0, access_hash=1)),
    )


class MessageOptionsTest(unittest.IsolatedAsyncioTestCase):
    async def test_metadata_reaches_every_read_path_and_structured_output(self):
        msg = message(42)
        client = FakeClient(messages=[msg], entity=SimpleNamespace(title='Group'),
                            result=SimpleNamespace(dialogs=[]))
        ctx = context(client)
        plain, = await server.get_messages(ctx, CHAT)
        self.assertEqual(set(plain), {'message_id', 'text', 'date', 'sender', 'topic_id'})
        options = dict(include_media=True, include_location=True)
        row, = await server.get_messages(ctx, CHAT, **options)
        self.assertIn('location', row)
        self.assertIn('media', row)
        self.assertEqual(await server.search_history(ctx, CHAT, 'test', **options), [row])
        digest, = await server.get_digest(ctx, sources=[{'chat_id': CHAT}], **options)
        self.assertEqual(digest['messages'], [row])
        client.get_input_entity = AsyncMock(return_value=types.InputPeerChannel(42, 0))
        client.result = SimpleNamespace(messages=[msg])
        self.assertEqual(await server.search_history(ctx, CHAT, 'test', topic_id=4, **options), [row])
        with patch.object(server.mcp, 'get_context', return_value=ctx):
            content, structured = await server.mcp.call_tool('get_messages', {'chat_id': CHAT, **options})
        self.assertEqual(structured['result'], [row])
        self.assertEqual(json.loads(content[0].text), row)

    async def test_replies_use_page_and_one_batch_without_chaining_or_location_leak(self):
        client = FakeClient(messages=[message(6, parent=5), message(5, parent=1), message(4, parent=1)])
        client.get_messages = AsyncMock(return_value=[message(1)])
        rows = await server.get_messages(context(client), CHAT, include_replies=True, include_media=True)
        client.get_messages.assert_awaited_once_with(CHAT, ids=[1])
        self.assertEqual([r['reply']['message_id'] for r in rows], [5, 1, 1])
        self.assertNotIn('reply', rows[0]['reply'])
        self.assertNotIn('location', rows[1]['reply'])
        self.assertIn('media', rows[1]['reply'])

    async def test_replies_ignore_missing_or_wrong_peer_or_topic(self):
        client = FakeClient(messages=[message(10, parent=6, topic=2)])
        for result in (None, message(6, parent=3, topic=3),
                       message(6, parent=2, topic=2, peer=types.PeerChannel(99))):
            client.get_messages = AsyncMock(return_value=[result])
            row, = await server.get_messages(context(client), CHAT, topic_id=2, include_replies=True)
            self.assertNotIn('reply', row)
            self.assertEqual(row['reply_to_message_id'], 6)
            self.assertEqual(row['topic_id'], 2)

    async def test_json_opt_in_does_not_change_csv_or_text_projection(self):
        ctx = context(FakeClient(messages=[message(1)]))
        with tempfile.TemporaryDirectory() as tmp, patch.object(server, 'EXPORT_BASE_DIR', Path(tmp)):
            for fmt in ('json', 'csv', 'txt'):
                result = await server.export_messages(ctx, CHAT, NOW.date(), NOW.date(), format=fmt,
                                                      include_media=True, include_location=True)
                body = Path(result['file_path']).read_text()
                if fmt == 'json':
                    self.assertIn('location', json.loads(body)[0])
                elif fmt == 'csv':
                    self.assertEqual([len(row) for row in csv.reader(body.splitlines())], [5, 5])
                else:
                    self.assertNotIn('location', body)
