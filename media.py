"""Read Telegram metadata without fetching files or exposing raw TL objects."""

from datetime import timedelta

from telethon import types

from schema import LocationInfo, MediaInfo, MediaKind


_KINDS: dict[type, MediaKind] = {
    types.MessageMediaGeo: "geo",
    types.MessageMediaGeoLive: "live_location",
    types.MessageMediaVenue: "venue",
    types.MessageMediaWebPage: "preview",
    types.MessageMediaStory: "preview",
    types.MessageMediaContact: "contact",
    types.MessageMediaPoll: "poll",
    types.MessageMediaDice: "dice",
    types.MessageMediaGame: "game",
    types.MessageMediaInvoice: "invoice",
}


def static_sizes(sizes):
    """Return (static variant, byte count) pairs, largest image first."""
    result = []
    for item in sizes or ():
        if isinstance(item, types.PhotoSize):
            size = item.size
        elif isinstance(item, types.PhotoSizeProgressive) and item.sizes:
            size = max(item.sizes)
        elif isinstance(item, types.PhotoCachedSize):
            size = len(item.bytes)
        else:
            continue
        result.append((item, size))
    return sorted(result, key=lambda pair: (pair[0].w * pair[0].h, pair[1]), reverse=True)


def document_filename(document: types.Document) -> str | None:
    return next((attr.file_name for attr in document.attributes
                 if isinstance(attr, types.DocumentAttributeFilename)), None)


def _document_info(document: types.Document) -> MediaInfo:
    info: MediaInfo = {"kind": "document", "mime_type": document.mime_type, "size": document.size}
    name = document_filename(document)
    if name:
        info["filename"] = name
    for attr in document.attributes:
        if isinstance(attr, (types.DocumentAttributeVideo, types.DocumentAttributeImageSize)):
            info["width"], info["height"] = attr.w, attr.h
        if isinstance(attr, (types.DocumentAttributeAudio, types.DocumentAttributeVideo)):
            info["duration_seconds"] = attr.duration
        if isinstance(attr, types.DocumentAttributeSticker):
            info["kind"] = "sticker"
        elif isinstance(attr, types.DocumentAttributeCustomEmoji):
            info["kind"] = "custom_emoji"
        elif isinstance(attr, types.DocumentAttributeAnimated) and info["kind"] in ("document", "video"):
            info["kind"] = "animation"
        elif isinstance(attr, types.DocumentAttributeVideo) and info["kind"] == "document":
            info["kind"] = "video"
        elif isinstance(attr, types.DocumentAttributeAudio):
            info["kind"] = "voice" if attr.voice else "audio"
    return info


def _location_info(msg, media) -> LocationInfo | None:
    if not isinstance(media, (types.MessageMediaGeo, types.MessageMediaGeoLive, types.MessageMediaVenue)):
        return None
    if not isinstance(media.geo, types.GeoPoint):
        return None
    info: LocationInfo = {"latitude": media.geo.lat, "longitude": media.geo.long}
    if isinstance(media, types.MessageMediaVenue):
        info["venue_name"], info["venue_address"] = media.title, media.address
    if isinstance(media, types.MessageMediaGeoLive):
        info["live_period"] = media.period
        info["live_expiry"] = None
        if msg.date and 0 < media.period < 0x7FFFFFFF:
            info["live_expiry"] = (msg.date + timedelta(seconds=media.period)).isoformat()
    return info


def classify_message(msg) -> tuple[MediaInfo | None, LocationInfo | None]:
    if isinstance(msg, types.MessageService):
        return {"kind": "service"}, None
    media = getattr(msg, "media", None)
    if media is None or isinstance(media, types.MessageMediaEmpty):
        return None, None

    info: MediaInfo = {"kind": _KINDS.get(type(media), "unknown")}
    if isinstance(media, types.MessageMediaPhoto) and isinstance(media.photo, types.Photo):
        info["kind"] = "photo"
        sizes = static_sizes(media.photo.sizes)
        if sizes:
            variant, size = sizes[0]
            info.update(width=variant.w, height=variant.h, size=size)
    elif isinstance(media, types.MessageMediaDocument) and isinstance(media.document, types.Document):
        info = _document_info(media.document)
    if getattr(msg, "grouped_id", None) is not None:
        info["grouped_id"] = str(msg.grouped_id)
    return info, _location_info(msg, media)
