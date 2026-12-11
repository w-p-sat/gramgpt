import asyncio
import hashlib
import re
import struct
import zlib
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import func, select

from database import DATA_DIR
from mailing_models import MailingMedia, MailingStorage
from parser_service import write_transaction
from vacancy_api import utc_now

MEDIA_ROOT = DATA_DIR / "mailing_media"
MAX_UPLOAD = 32 * 2**20
DEFAULT_STORAGE = 256 * 2**20
_upload_lock = asyncio.Lock()


def media_path(media: MailingMedia) -> Path:
    return MEDIA_ROOT / (media.id + media.suffix)


def _png(data: bytes) -> bool:
    offset = 8
    image_data = False
    while offset + 12 <= len(data):
        size, tag = struct.unpack_from(">I4s", data, offset)
        end = offset + 8 + size
        if end + 4 > len(data):
            return False
        if zlib.crc32(memoryview(data)[offset + 4:end]) != struct.unpack_from(">I", data, end)[0]:
            return False
        if offset == 8:
            if tag != b"IHDR" or size != 13:
                return False
            width, height = struct.unpack_from(">II", data, offset + 8)
            if not (1 <= width <= 8192 and 1 <= height <= 8192):
                return False
        if tag == b"IDAT" and size:
            image_data = True
        if tag == b"IEND":
            return image_data and size == 0 and end + 4 == len(data)
        offset = end + 4
    return False


def _jpeg(data: bytes) -> bool:
    offset = 2
    dimensions = False
    while offset + 4 <= len(data) and data[offset] == 255:
        offset += 1
        while offset < len(data) and data[offset] == 255:
            offset += 1
        if offset + 2 >= len(data):
            return False
        tag = data[offset]
        if tag == 0xDA:
            return dimensions and data.endswith(b"\xff\xd9")
        size = struct.unpack_from(">H", data, offset + 1)[0]
        if size < 2 or offset + 1 + size > len(data):
            return False
        if tag in (0xC0, 0xC1, 0xC2) and size >= 7:
            height, width = struct.unpack_from(">HH", data, offset + 4)
            dimensions = 1 <= width <= 8192 and 1 <= height <= 8192
        offset += 1 + size
    return False


def _mp4(data: bytes) -> bool:
    offset, boxes = 0, set()
    while offset + 8 <= len(data):
        size, tag = struct.unpack_from(">I4s", data, offset)
        if size < 8 or offset + size > len(data) or (offset == 0 and (tag != b"ftyp" or size < 16)):
            return False
        if size > 8:
            boxes.add(tag)
        offset += size
    return offset == len(data) and {b"ftyp", b"moov", b"mdat"}.issubset(boxes)


def _static_webp_sticker(data: bytes) -> bool:
    if not (20 <= len(data) <= 512 * 1024 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
            and int.from_bytes(data[4:8], "little") + 8 == len(data)):
        return False
    offset, image, canvas = 12, None, None
    while offset + 8 <= len(data):
        tag, size = struct.unpack_from("<4sI", data, offset)
        start, end = offset + 8, offset + 8 + size
        if end + (size & 1) > len(data) or tag in (b"ANIM", b"ANMF"):
            return False
        payload = data[start:end]
        if tag == b"VP8X" and size == 10:
            if payload[0] & 2:
                return False
            canvas = (1 + int.from_bytes(payload[4:7], "little"), 1 + int.from_bytes(payload[7:10], "little"))
        if tag == b"VP8L" and size > 5 and payload[0] == 0x2F:
            packed = int.from_bytes(payload[1:5], "little")
            image = (1 + (packed & 0x3FFF), 1 + ((packed >> 14) & 0x3FFF))
        if tag == b"VP8 " and size > 10 and payload[3:6] == b"\x9d\x01\x2a":
            image = tuple(value & 0x3FFF for value in struct.unpack_from("<HH", payload, 6))
        offset = end + (size & 1)
    return bool(offset == len(data) and image and (canvas is None or canvas == image)
                and max(image) == 512 and min(image) >= 1)


def validate_media(path: Path) -> tuple[str, str]:
    # The streaming upload enforces MAX_UPLOAD before this bounded validation.
    data = path.read_bytes()
    if data.startswith(b"\x89PNG\r\n\x1a\n") and _png(data):
        return "photo", ".png"
    if data.startswith(b"\xff\xd8") and _jpeg(data):
        return "photo", ".jpg"
    if _mp4(data):
        return "video", ".mp4"
    if _static_webp_sticker(data):
        return "sticker", ".webp"
    if data.startswith((b"%PDF-1.", b"%PDF-2.")):
        trailer = re.search(rb"startxref\s+([0-9]{1,10})\s+%%EOF\s*\Z", data[-1024:])
        if trailer:
            offset = int(trailer[1])
            if data.startswith(b"xref", offset) or re.match(rb"\d+\s+\d+\s+obj\b", data[offset:offset + 32]):
                return "document", ".pdf"
    raise ValueError("Unsupported or invalid media container")


async def media_usage(db) -> tuple[int, int]:
    row = await db.get(MailingStorage, 1)
    used = await db.scalar(select(func.coalesce(func.sum(MailingMedia.size), 0)))
    return used, row.max_bytes if row else DEFAULT_STORAGE


async def upload_media(db, request, *, library_photo=False) -> MailingMedia:
    if _upload_lock.locked():
        raise HTTPException(409, "Інше вкладення вже завантажується")
    async with _upload_lock:
        identity = uuid4().hex
        digest = hashlib.sha256()
        size = 0
        await asyncio.to_thread(MEDIA_ROOT.mkdir, parents=True, exist_ok=True)
        partial = MEDIA_ROOT / (identity + ".partial")
        destination = None
        committed = False
        try:
            with partial.open("xb") as output:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > MAX_UPLOAD:
                        raise HTTPException(413, "Розмір вкладення перевищує 32 МіБ")
                    digest.update(chunk)
                    await asyncio.to_thread(output.write, chunk)
            try:
                kind, suffix = await asyncio.to_thread(validate_media, partial)
            except ValueError:
                raise HTTPException(422, "Підтримуються PNG, JPEG, MP4, PDF і статичні WebP-стікери") from None
            if library_photo and kind != "photo":
                raise HTTPException(422, "Бібліотека підтримує зображення PNG і JPEG")
            checksum = digest.hexdigest()
            await write_transaction(db)
            if library_photo:
                matches = await db.scalars(select(MailingMedia).where(
                    MailingMedia.kind == "photo", MailingMedia.sha256 == checksum,
                ).order_by(MailingMedia.uploaded_at, MailingMedia.id))
                for existing in matches:
                    if await asyncio.to_thread(available_media, existing):
                        return existing
            used, maximum = await media_usage(db)
            if used + size > maximum:
                raise HTTPException(409, "Вичерпано ліміт локального медіасховища")
            row = MailingMedia(id=identity, kind=kind, suffix=suffix, sha256=checksum,
                               size=size, uploaded_at=utc_now())
            destination = media_path(row)
            partial.replace(destination)
            db.add(row)
            await db.commit()
            committed = True
            return row
        finally:
            partial.unlink(missing_ok=True)
            if destination is not None and not committed:
                destination.unlink(missing_ok=True)


def available_media(media: MailingMedia) -> bool:
    try:
        size = media_path(media).stat().st_size
        if size != media.size:
            return False
        with media_path(media).open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == media.sha256
    except OSError:
        return False
