"""Decode authenticated Discord messages into platform-independent identity and IR."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

from src.discord_api.events import Channel, Dispatch, Message
from src.discord_api.markdown import parse_markup
from ...message_ir import EmoteNode, MediaNode, MentionNode, MessageBody, TextNode
from ...platform_types import ActorKey, EndpointKey

if TYPE_CHECKING:
    from .authority import DiscordIdentity

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DecodedMessage:
    endpoint: EndpointKey = field(repr=False)
    actor: ActorKey = field(repr=False)
    native_message_id: str = field(repr=False)
    event_id: None
    sender_display: str = field(repr=False)
    platform_role: str
    body: MessageBody = field(repr=False)
    mentions_bot: bool
    occurred_at: int
    received_at: int
    reply_to_native_message_id: str | None = field(repr=False)


def _body(message: Message) -> MessageBody:
    nodes = []
    mentions = {item.user.id: item for item in message.mentions}
    for token in parse_markup(message.content):
        index = len(nodes)
        if token.kind == "user" and token.id in mentions:
            mention = mentions[token.id]
            display = (mention.member.nick if mention.member else None) or mention.user.global_name or mention.user.username
            nodes.append(MentionNode(index, token.id, display))
        elif token.kind == "emoji":
            nodes.append(EmoteNode(index, token.id, token.name or "", {"animated": token.animated}))
        else:
            nodes.append(TextNode(index, token.text))
    for attachment in message.attachments:
        mime = attachment.content_type or ""
        kind = next((k for k in ("image", "video", "audio") if mime.startswith(k + "/")), "file")
        nodes.append(MediaNode(len(nodes), kind, attachment.url, attachment.filename,
                               attachment.description or "", mime, "discord_attachment",
                               {"id": attachment.id, "size": attachment.size}))
    for sticker in message.stickers:
        nodes.append(MediaNode(len(nodes), "sticker", name=sticker.name, source_type="discord_sticker",
                               raw_data={"id": sticker.id, "format_type": sticker.format_type}))
    return MessageBody(tuple(nodes))


def _reply(message: Message) -> str | None:
    ref = message.message_reference
    if (not ref or ref.type != 0 or not ref.message_id or ref.channel_id != message.channel_id
            or (ref.guild_id is not None and ref.guild_id != message.guild_id)):
        return None
    quoted = message.referenced_message
    if quoted and (quoted.id != ref.message_id or quoted.channel_id != message.channel_id
                   or quoted.guild_id != message.guild_id):
        return None
    return ref.message_id


def decode_message(dispatch: Dispatch, identity: DiscordIdentity, now: int) -> DecodedMessage | None:
    if type(now) is not int or now < 0:
        raise ValueError("received_at must be a nonnegative integer")
    message = dispatch.data
    if dispatch.event_type != "MESSAGE_CREATE" or not isinstance(message, Message):
        return None
    if message.author.bot or message.author.id == identity.bot_user_id:
        return None
    channel = identity.channels.get(message.channel_id)
    if message.guild_id is not None:
        if not channel or channel.type != 0 or channel.guild_id != message.guild_id or message.guild_id not in identity.guilds:
            logger.info("Ignoring unknown or unsupported Discord guild channel")
            return None
        kind = "group"
    else:
        if channel and (channel.type != 1 or channel.guild_id is not None):
            logger.info("Ignoring unsupported Discord private channel")
            return None
        kind = "private"
    endpoint = EndpointKey(identity.account, kind,
                           message.guild_id + '/' + message.channel_id if kind == 'group' else message.channel_id)
    actor = ActorKey(identity.account, "user", "", message.author.id)
    if kind == "private":
        if not identity.host_owner(actor):
            return None
        peer = identity.dm_peers.get(message.channel_id)
        if peer is not None and peer != actor.native_user_id:
            return None
        if channel is None:
            identity.channels[message.channel_id] = Channel(message.channel_id, None, None, 1, None)
        identity.dm_peers[message.channel_id] = actor.native_user_id
    else:
        identity.members.setdefault(message.channel_id, set()).add(actor.native_user_id)
        identity.member_roles[(message.guild_id, actor.native_user_id)] = message.member.roles if message.member else None
    try:
        timestamp = datetime.fromisoformat(message.timestamp.replace("Z", "+00:00"))
        if timestamp.tzinfo is None:
            raise ValueError
        occurred = int(timestamp.timestamp())
        if occurred < 0 or occurred > now:
            occurred = now
    except (ValueError, OverflowError, OSError):
        occurred = now
    display = (message.member.nick if message.member else None) or message.author.global_name or message.author.username
    return DecodedMessage(endpoint, actor, message.id, None, display, identity.role(message), _body(message),
                          any(m.user.id == identity.bot_user_id for m in message.mentions),
                          occurred, now, _reply(message))
