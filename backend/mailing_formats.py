MEDIA_RIGHTS = {
    "photo": "can_send_photos",
    "video": "can_send_videos",
    "document": "can_send_docs",
    "sticker": "can_send_stickers",
}

MEDIA_APPROVALS = {kind: f"allow_{kind}" for kind in MEDIA_RIGHTS}
from telethon.extensions import markdown
from telethon.tl import types



TEXT_ENTITY_TYPES = {
    types.MessageEntityBold: "bold", types.MessageEntityItalic: "italic",
    types.MessageEntityStrike: "strike", types.MessageEntityCode: "code",
    types.MessageEntityPre: "pre", types.MessageEntityTextUrl: "link",
}


def format_mailing_text(text: str, text_format: str) -> tuple[str, list[dict]]:
    if text_format != "markdown":
        return text, []
    displayed, entities = markdown.parse(text)
    return displayed, [
        {"kind": TEXT_ENTITY_TYPES[type(entity)], "start": entity.offset, "end": entity.offset + entity.length,
         "url": getattr(entity, "url", None)}
        for entity in entities if type(entity) in TEXT_ENTITY_TYPES
    ]
