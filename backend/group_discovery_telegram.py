import re

from telethon.errors import ChannelInvalidError, ChannelPrivateError, UsernameInvalidError, UsernameNotOccupiedError
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.tl.functions.contacts import SearchRequest
from telethon.tl.functions.messages import SearchGlobalRequest
from telethon.tl.types import Channel, ChannelForbidden, InputMessagesFilterEmpty, InputPeerEmpty, User
from telethon.utils import get_peer_id

from telegram_service import (
    DialogSyncError, TelegramClient, TELEGRAM_API_HASH, TELEGRAM_API_ID,
    get_session_path, guarded_telegram_read,
)
from parser_telegram_load import parser_client

USERNAME = re.compile(r"[a-zA-Z0-9_]{1,32}\Z")


class GroupSearchInterrupted(Exception):
    pass


def active_username(entity):
    candidates = [entity.username]
    candidates.extend(item.username for item in entity.usernames or () if item.active)
    return next((name for name in candidates if name and USERNAME.fullmatch(name)), None)


def sending_rights(bans):
    if bans is None:
        return {name: None for name in ("text", "photo", "video", "document", "link_previews")}
    all_messages = bool(bans.send_messages or bans.view_messages)
    return {
        "text": not (all_messages or bans.send_plain),
        "photo": not (all_messages or bans.send_media or bans.send_photos),
        "video": not (all_messages or bans.send_media or bans.send_videos),
        "document": not (all_messages or bans.send_media or bans.send_docs),
        "link_previews": not (all_messages or bans.embed_links),
    }


def channel_snapshot(entity, full=None, *, unavailable=False, check_rights=True):
    username = active_username(entity)
    channel = bool(entity.broadcast and not entity.megagroup)
    restricted = unavailable or bool(entity.restricted)
    public_rules = entity.default_banned_rights if check_rights and not entity.min and not restricted else None
    rights = sending_rights(public_rules)
    if channel:
        rights = dict.fromkeys(rights, False)
    account_rights = sending_rights(None)
    if check_rights and not restricted and not entity.left and not entity.min:
        if entity.creator or entity.admin_rights:
            # Administrative privileges apply to this account only.
            if not channel:
                account_rights = dict.fromkeys(rights, True)
            else:
                account_rights["text"] = bool(entity.creator or entity.admin_rights.post_messages)
        elif not channel:
            individual = sending_rights(entity.banned_rights)
            account_rights = {
                key: False if False in (allowed, individual[key]) else allowed
                for key, allowed in rights.items()
            }
    slow_mode = getattr(full, "slowmode_seconds", None)
    if slow_mode is None and not entity.slowmode_enabled and not entity.min and not restricted:
        slow_mode = 0
    if restricted:
        status = "unavailable"
    elif rights["text"] is False:
        status = "closed"
    elif rights["text"] is None:
        status = "review"
    elif slow_mode or False in rights.values():
        status = "limited"
    else:
        status = "open"
    members = getattr(full, "participants_count", None)
    return {
        "id": get_peer_id(entity), "title": entity.title, "username": username,
        "link": f"https://t.me/{username}" if username else None,
        "kind": "channel" if channel else "supergroup",
        "description": getattr(full, "about", None),
        "metadata_complete": full is not None,
        "members": members if members is not None else entity.participants_count,
        "status": status, "rights": rights, "account_rights": account_rights,
        "public_access": bool(username and not restricted and not entity.min and entity.access_hash is not None),
        "is_member": None if entity.min or restricted else not entity.left,
        "join_to_send": None if entity.min or restricted else bool(entity.join_to_send),
        "history_readable": None,
        "membership_required": bool(entity.join_to_send),
        "join_request": bool(entity.join_request), "online_count": getattr(full, "online_count", None),
        "slow_mode": slow_mode, "admins_only": True if channel else None if public_rules is None else bool(public_rules.send_messages),
        "advertising_allowed": None,
    }


async def inspect_channel(client, entity, check_rights, needs_details=None):
    shallow = channel_snapshot(entity, check_rights=check_rights)
    if entity.restricted or entity.min or entity.access_hash is None:
        return shallow
    if not check_rights and not (needs_details and needs_details(shallow)):
        return shallow
    try:
        result = await client(GetFullChannelRequest(entity))
    except (ChannelPrivateError, ChannelInvalidError):
        return channel_snapshot(entity, unavailable=True)
    updated = next((chat for chat in result.chats if isinstance(chat, Channel) and chat.id == entity.id), entity)
    return channel_snapshot(updated, result.full_chat, check_rights=check_rights)


@guarded_telegram_read
async def discover_public_groups(
    phone, *, query=None, username=None, limit=20, kinds=("supergroup",), check_rights=True, can_continue=None,
    catalog_usernames=(), diagnose=None, global_groups=False, inspect_candidate=None, needs_details=None,
    search_metrics=None,
):
    client = parser_client(TelegramClient(
        str(get_session_path(phone)), TELEGRAM_API_ID, TELEGRAM_API_HASH,
        receive_updates=False, flood_sleep_threshold=0, request_retries=0,
    ))
    if search_metrics is not None:
        search_metrics["excluded"] = 0
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise DialogSyncError("unauthorized")
        if can_continue and not await can_continue():
            raise GroupSearchInterrupted
        if username is not None:
            if not USERNAME.fullmatch(username):
                raise ValueError("Invalid public username")
            try:
                entity = await client.get_entity("@" + username)
            except (UsernameInvalidError, UsernameNotOccupiedError, ChannelPrivateError, ChannelInvalidError, ValueError) as error:
                if diagnose:
                    reason = {
                        UsernameInvalidError: "telegram_username_invalid",
                        UsernameNotOccupiedError: "telegram_username_not_occupied",
                        ChannelPrivateError: "telegram_private_group",
                        ChannelInvalidError: "telegram_group_invalid",
                    }.get(type(error), "telegram_username_unavailable")
                    diagnose("unavailable", reason)
                return []
            if diagnose:
                if isinstance(entity, User):
                    diagnose("bot_profile", "telegram_bot" if entity.bot else "telegram_profile")
                elif isinstance(entity, ChannelForbidden):
                    diagnose("unavailable", "telegram_private_group")
                elif isinstance(entity, Channel) and entity.broadcast and not entity.megagroup:
                    diagnose("channel", "telegram_broadcast_channel")
                elif not isinstance(entity, Channel) or not active_username(entity):
                    diagnose("unavailable", "telegram_no_public_group")
                if not isinstance(entity, Channel) or not entity.megagroup or not active_username(entity):
                    return []
            entities = [entity]
        else:
            if global_groups:
                result = await client(SearchGlobalRequest(q=query, filter=InputMessagesFilterEmpty(), groups_only=True,
                                                           min_date=None, max_date=None, offset_rate=0,
                                                           offset_peer=InputPeerEmpty(), offset_id=0, limit=limit))
            else:
                result = await client(SearchRequest(q=query, limit=limit))
            if search_metrics is not None:
                search_metrics["returned"] = len(result.chats)
            candidates = []
            for name in catalog_usernames:
                if can_continue and not await can_continue():
                    raise GroupSearchInterrupted
                try:
                    entity = await client.get_entity("@" + name)
                except (UsernameInvalidError, UsernameNotOccupiedError, ChannelPrivateError, ValueError):
                    continue
                if isinstance(entity, Channel) and entity.megagroup:
                    candidates.append(entity)
            # Keep the Telegram discovery results and the selected catalog matches in one deduplicated batch.
            entities = [*candidates, *result.chats]
        public = {}
        for entity in entities:
            if not isinstance(entity, Channel) or not active_username(entity):
                if search_metrics is not None:
                    search_metrics["excluded"] += 1
                continue
            if not entity.megagroup and not entity.broadcast:
                if search_metrics is not None:
                    search_metrics["excluded"] += 1
                continue
            kind = "supergroup" if entity.megagroup else "channel"
            if username is None and kind not in kinds:
                if search_metrics is not None:
                    search_metrics["excluded"] += 1
                continue
            if inspect_candidate and not inspect_candidate(get_peer_id(entity), entity.title, active_username(entity), kind):
                continue
            public[get_peer_id(entity)] = entity
        snapshots = []
        for index, entity in enumerate(list(public.values())[:limit]):
            if can_continue and not await can_continue():
                raise GroupSearchInterrupted
            if query is not None and index > 0:
                snapshots.append(channel_snapshot(entity, check_rights=False))
            else:
                snapshots.append(await inspect_channel(client, entity, check_rights, needs_details))
        return snapshots
    finally:
        await client.disconnect()
