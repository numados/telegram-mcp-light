import base64
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from mcp.shared.memory import create_connected_server_and_client_session
from telethon import TelegramClient, types, utils
from telethon.sessions import MemorySession

import server
from config import TransferLimits
from tests.test_tools import DATE, context_for
from transfers import TransferGate


PEER = types.PeerChannel(42)
CHAT = utils.get_peer_id(PEER)
PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=')


def photo():
    sizes = [types.PhotoSize('m', 320, 240, len(PNG)),
             types.PhotoSizeProgressive('y', 1400, 900, [400, 900, 1500])]
    return types.MessageMediaPhoto(photo=types.Photo(
        id=10, access_hash=0, file_reference=b'', date=DATE, sizes=sizes, dc_id=1,
        video_sizes=[types.VideoSize('v', 640, 480, 2000)],
    ))


def document(size, mime='application/octet-stream', name='example.bin'):
    return types.MessageMediaDocument(document=types.Document(
        id=12, access_hash=0, file_reference=b'', date=DATE, mime_type=mime, size=size, dc_id=1,
        attributes=[types.DocumentAttributeFilename(name)],
    ))


class AttachmentToolsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.msg = types.Message(id=5, peer_id=PEER, date=DATE, media=photo())
        self.chat = types.Channel(id=42, title='Group', photo=types.ChatPhotoEmpty(), date=DATE)
        self.client = SimpleNamespace(get_entity=AsyncMock(return_value=self.chat),
                                      get_messages=AsyncMock(return_value=self.msg),
                                      download_media=AsyncMock(side_effect=self.write))
        self.ctx = context_for(self.client)
        self.state = self.ctx.request_context.lifespan_context
        self.state.transfers = TransferGate(TransferLimits())
        self.payload = PNG
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.directory = Path(tmp).resolve() / 'attachments'
        self.enterContext(patch.object(server, 'ATTACHMENT_DIR', self.directory))

    async def write(self, msg, *, file, thumb):
        file.write(self.payload)
        return file

    async def test_mcp_session_preserves_budget_and_rejects_client_self_approval(self):
        self.client.disconnect = AsyncMock()
        with (patch.object(server, 'load_dotenv'), patch.object(server, 'load_telegram_credentials'),
              patch.object(server, 'build_telegram_client', return_value=self.client),
              patch.object(server, 'connect_and_authorize', new_callable=AsyncMock),
              patch.object(TransferLimits, 'from_env', return_value=TransferLimits(budget=len(PNG))),
              patch('transfers.confirm_locally', return_value=False) as prompt):
            async with create_connected_server_and_client_session(server.mcp) as session:
                params = {'chat_id': CHAT, 'message_id': 5}
                first = await session.call_tool('get_message_photo', params)
                self.assertFalse(first.isError)
                self.assertEqual(first.content[0].type, 'image')
                second = await session.call_tool('get_message_photo', params)
                self.assertTrue(second.isError)
                self.assertIn('approval_required', second.content[0].text)
                prompt.assert_not_awaited()
                third = await session.call_tool('get_message_photo', dict(params, request_approval=True))
                self.assertTrue(third.isError)
                self.assertIn('denied', third.content[0].text)
                prompt.assert_awaited_once()
        self.client.download_media.assert_awaited_once()
        self.client.disconnect.assert_awaited_once()

    async def test_preview_reaches_mcp_as_image_not_text(self):
        with patch.object(server.mcp, 'get_context', return_value=self.ctx):
            result = await server.mcp.call_tool('get_message_photo', {'chat_id': CHAT, 'message_id': 5})
        image, = result
        self.assertEqual((image.type, image.mimeType), ('image', 'image/png'))
        self.assertEqual(base64.b64decode(image.data), PNG)
        self.assertEqual(self.client.download_media.await_args.kwargs['thumb'], 'm')
        self.assertFalse(self.directory.exists())

    async def test_real_telethon_dispatch_with_offline_chunks(self):
        client = TelegramClient(MemorySession(), 1, 'offline')
        client.get_entity = self.client.get_entity
        client.get_messages = self.client.get_messages
        self.state.client = client
        requests = []

        async def chunks(location, **kwargs):
            requests.append(location)
            yield PNG[:10]
            yield PNG[10:]

        client._iter_download = chunks
        image = await server.get_message_photo(self.ctx, CHAT, 5)
        self.assertEqual(image.data, PNG)
        self.assertEqual(requests[0].thumb_size, 'm')
        self.msg.media = document(len(PNG))
        with patch.object(server.mcp, 'get_context', return_value=self.ctx):
            _, result = await server.mcp.call_tool('download_attachment', {'chat_id': CHAT, 'message_id': 5})
        self.assertEqual(Path(result['file_path']).read_bytes(), PNG)
        self.assertEqual(requests[1].thumb_size, '')
        self.assertEqual(self.state.transfers.used, 2 * len(PNG))

    async def test_blocks_non_file_media_and_oversize_before_download(self):
        for media in (types.MessageMediaWebPage(webpage=types.WebPageEmpty(id=1)),
                      types.MessageMediaGeo(types.GeoPointEmpty()),
                      document(self.state.transfers.limits.download + 1)):
            self.msg.media = media
            with self.assertRaises(ValueError):
                await server.download_attachment(self.ctx, CHAT, 5)
        self.client.download_media.assert_not_awaited()
        self.assertFalse(self.directory.exists())

    async def test_full_uses_largest_static_variant_not_video(self):
        self.payload = b'\xff\xd8\xff' + bytes(1495) + b'\xff\xd9'
        image = await server.get_message_photo(self.ctx, CHAT, 5, quality='full')
        self.assertEqual(image.to_image_content().mimeType, 'image/jpeg')
        self.assertEqual(self.client.download_media.await_args.kwargs['thumb'], 'y')

    async def test_images_as_documents_and_mislabeled_contents(self):
        self.msg.media = document(len(PNG), 'image/png', 'image.png')
        await server.get_message_photo(self.ctx, CHAT, 5)
        self.payload = b'x' * len(PNG)
        with self.assertRaisesRegex(ValueError, 'image'):
            await server.get_message_photo(self.ctx, CHAT, 5)

    async def test_video_only_downloaded_as_opaque_file(self):
        self.payload = b'opaque file contents'
        self.msg.media = document(len(self.payload), 'video/mp4', 'clip.mp4')
        with self.assertRaises(ValueError):
            await server.get_message_photo(self.ctx, CHAT, 5)
        self.client.download_media.assert_not_awaited()
        result = await server.download_attachment(self.ctx, CHAT, 5)
        path = Path(result['file_path'])
        self.assertEqual(path.parent, self.directory)
        self.assertEqual(path.read_bytes(), self.payload)
        self.assertEqual(result['size_bytes'], len(self.payload))
        self.assertEqual(result['file_name'], 'clip.mp4')
        self.assertEqual(result['mime_type'], 'video/mp4')

    async def test_approval_needed_before_any_bytes_and_shared_across_tools(self):
        self.state.transfers = TransferGate(TransferLimits(budget=len(PNG)))
        await server.get_message_photo(self.ctx, CHAT, 5)
        self.msg.media = document(len(PNG))
        with self.assertRaisesRegex(ValueError, 'approval_required'):
            await server.download_attachment(self.ctx, CHAT, 5)
        self.assertEqual(self.client.download_media.await_count, 1)
        self.assertFalse(self.directory.exists())
        with patch('transfers.confirm_locally', return_value=True):
            await server.download_attachment(self.ctx, CHAT, 5, request_approval=True)
        self.assertEqual(self.client.download_media.await_count, 2)

    async def test_changed_attachment_after_prompt_never_downloads(self):
        self.state.transfers = TransferGate(TransferLimits(automatic=0))
        changed = types.Message(id=5, peer_id=PEER, date=DATE, media=document(5))
        self.client.get_messages.side_effect = [self.msg, changed]
        with patch('transfers.confirm_locally', return_value=True):
            with self.assertRaisesRegex(ValueError, 'changed'):
                await server.download_attachment(self.ctx, CHAT, 5, request_approval=True)
        self.client.download_media.assert_not_awaited()

    async def test_no_file_on_interruption_or_underreported_size(self):
        self.msg.media = document(2)
        with self.assertRaisesRegex(ValueError, 'limit'):
            await server.download_attachment(self.ctx, CHAT, 5)
        self.client.download_media.side_effect = OSError('interrupted')
        with self.assertRaises(OSError):
            await server.download_attachment(self.ctx, CHAT, 5)
        self.assertEqual(list(self.directory.iterdir()), [])

    async def test_http_is_denied_without_a_lease(self):
        self.state.http_config = object()
        for tool in (server.get_message_photo, server.download_attachment):
            with self.assertRaisesRegex(ValueError, 'HTTP'):
                await tool(self.ctx, CHAT, 5)
        self.client.get_entity.assert_not_awaited()

    async def test_restricted_missing_or_wrong_chat_never_fetch_bytes(self):
        for field, value in [('noforwards', True), ('ttl_period', 60), ('id', 6),
                             ('peer_id', types.PeerChannel(123))]:
            with patch.object(self.msg, field, value), self.assertRaises(ValueError):
                await server.download_attachment(self.ctx, CHAT, 5)
        self.chat.noforwards = True
        with self.assertRaises(ValueError):
            await server.download_attachment(self.ctx, CHAT, 5)
        self.chat.noforwards = False
        self.msg.media.ttl_seconds = 1
        with self.assertRaises(ValueError):
            await server.get_message_photo(self.ctx, CHAT, 5)
        self.client.get_messages.return_value = None
        with self.assertRaises(ValueError):
            await server.download_attachment(self.ctx, CHAT, 5)
        self.client.download_media.assert_not_awaited()
