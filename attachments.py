"""Select Telegram-native attachments and stream only the authorized variant."""

import io
import mimetypes
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Literal, TypedDict

import anyio
from mcp.server.fastmcp import Image
from telethon import types, utils

from attachment_store import staged_attachment
from media import document_filename, static_sizes
from transfers import Transfer, TransferGate


class DownloadResult(TypedDict):
    file_path: str
    file_name: str
    mime_type: str
    size_bytes: int


@dataclass(frozen=True)
class _Selection:
    request: Transfer
    thumb: str | None
    name: str
    mime: str


_IMAGE_TYPES = {'image/jpeg', 'image/png', 'image/webp', 'image/gif'}


def _image_format(data: bytes) -> str:
    if data.startswith(b'\xff\xd8\xff'):
        return 'jpeg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'png'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return 'gif'
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return 'webp'
    raise ValueError('Unsupported image content')


def _variant(sizes, operation, cap):
    # The last Telegram size may be a video. Use the static size type, including
    # progressive JPEGs, which Telethon 1.46 does not accept as thumb objects.
    candidates = [(item, size) for item, size in static_sizes(sizes)
                  if operation == 'download' or 0 < size <= cap]
    if not candidates:
        raise ValueError('No static image within the size limit')
    if operation == 'preview':
        candidates.sort(key=lambda pair: (abs(max(pair[0].w, pair[0].h) - 640), pair[1]))
    item, size = candidates[0]
    return size, item.type


def _select(msg, operation, limits) -> _Selection:
    media = msg.media
    thumb = None
    if isinstance(media, types.MessageMediaPhoto) and isinstance(media.photo, types.Photo):
        item = media.photo
        size, thumb = _variant(item.sizes, operation, getattr(limits, operation))
        name, mime = f'photo-{msg.id}.jpg', 'image/jpeg'
    elif isinstance(media, types.MessageMediaDocument) and isinstance(media.document, types.Document):
        item = media.document
        mime = item.mime_type or 'application/octet-stream'
        name = document_filename(item) or f'file-{msg.id}{mimetypes.guess_extension(mime) or ".bin"}'
        size = item.size or None
        if operation != 'download':
            if not mime.startswith('image/') or any(isinstance(a, types.DocumentAttributeVideo) for a in item.attributes):
                raise ValueError('Not a still image; use download_attachment for files')
            # Telethon's document downloader reads thumb.size, which progressive
            # photo sizes lack. Fall back to the bounded file for small images.
            thumbs = [t for t in item.thumbs or ()
                      if isinstance(t, (types.PhotoSize, types.PhotoCachedSize))]
            if operation == 'preview' and thumbs:
                size, thumb = _variant(thumbs, operation, limits.preview)
            elif mime not in _IMAGE_TYPES:
                raise ValueError('Unsupported image format; use download_attachment')
    else:
        raise ValueError('Message has no downloadable native attachment')
    request = Transfer(msg.chat_id, msg.id, item.id, operation, size)
    return _Selection(request, thumb, name, mime)


async def _resolve(client, chat_id, message_id, operation, limits):
    if not chat_id or message_id <= 0:
        raise ValueError('Expected a chat and a positive message ID')
    chat = await client.get_entity(chat_id)
    if getattr(chat, 'noforwards', False):
        raise ValueError('Protected chat')
    msg = await client.get_messages(chat, ids=message_id)
    if (not isinstance(msg, types.Message) or msg.id != message_id
            or utils.get_peer_id(msg.peer_id) != utils.get_peer_id(chat)):
        raise ValueError('Message unavailable in this chat')
    if msg.noforwards or msg.ttl_period:
        raise ValueError('Protected or expiring message')
    if getattr(msg.media, 'ttl_seconds', None) is not None:
        raise ValueError('Expiring attachment')
    return msg, _select(msg, operation, limits)


async def _copy(client, msg, selected, permit, output: BinaryIO) -> int:
    with permit.writer(output) as sink:
        await client.download_media(msg, file=sink, thumb=selected.thumb)
        return sink.received


async def fetch_attachment(
    client, gate: TransferGate, chat_id: int, message_id: int,
    operation: Literal['preview', 'full', 'download'], request_approval: bool,
    directory: Path,
) -> Image | DownloadResult:
    """Check the message before fetching bytes and again after interactive approval."""
    started = anyio.current_time()
    args = client, chat_id, message_id, operation, gate.limits
    with anyio.fail_after(min(gate.limits.idle_seconds, gate.limits.total_seconds)):
        msg, selected = await _resolve(*args)
    async with gate.open(selected.request, request_approval, started=started) as permit:
        if permit.confirmed:
            with anyio.fail_after(gate.limits.idle_seconds):
                msg, current = await _resolve(*args)
            if current != selected:
                raise ValueError('Attachment changed; request fresh approval')
        if operation == 'download':
            with staged_attachment(directory, selected.name) as (stream, publish):
                size = await _copy(client, msg, selected, permit, stream)
                path = publish()
            return {'file_path': str(path), 'file_name': selected.name,
                    'mime_type': selected.mime, 'size_bytes': size}
        with io.BytesIO() as output:
            await _copy(client, msg, selected, permit, output)
            data = output.getvalue()
        return Image(data=data, format=_image_format(data))
