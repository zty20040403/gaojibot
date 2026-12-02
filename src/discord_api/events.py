"""The Discord v10 fields consumed by the platform adapter; no application policy."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class User:
    id: str
    username: str
    global_name: str | None
    bot: bool = False


@dataclass(frozen=True)
class Member:
    nick: str | None
    roles: tuple[str, ...]


@dataclass(frozen=True)
class Mention:
    user: User
    member: Member | None


@dataclass(frozen=True)
class Attachment:
    id: str
    filename: str
    size: int
    url: str
    content_type: str | None
    description: str | None


@dataclass(frozen=True)
class Sticker:
    id: str
    name: str
    format_type: int


@dataclass(frozen=True)
class MessageReference:
    message_id: str | None
    channel_id: str | None
    guild_id: str | None
    type: int = 0


@dataclass(frozen=True)
class Message:
    id: str
    channel_id: str
    guild_id: str | None
    author: User
    member: Member | None
    content: str
    timestamp: str
    type: int
    mentions: tuple[Mention, ...]
    mention_roles: tuple[str, ...]
    mention_everyone: bool
    attachments: tuple[Attachment, ...]
    stickers: tuple[Sticker, ...]
    message_reference: MessageReference | None
    referenced_message: Message | None
    raw: dict[str, Any] = field(repr=False)


@dataclass(frozen=True)
class Role:
    id: str
    name: str
    permissions: int
    bot_id: str | None


@dataclass(frozen=True)
class Channel:
    id: str
    guild_id: str | None
    name: str | None
    type: int
    parent_id: str | None


@dataclass(frozen=True)
class GuildSummary:
    id: str
    name: str


@dataclass(frozen=True)
class Guild:
    id: str
    name: str | None
    owner_id: str | None
    roles: tuple[Role, ...]
    channels: tuple[Channel, ...]
    unavailable: bool = False


@dataclass(frozen=True)
class GuildDelete:
    id: str
    unavailable: bool


@dataclass(frozen=True)
class RoleChange:
    guild_id: str
    role: Role


@dataclass(frozen=True)
class RoleDelete:
    guild_id: str
    role_id: str


@dataclass(frozen=True)
class Ready:
    user: User
    session_id: str
    resume_gateway_url: str
    guilds: tuple[str, ...]


@dataclass(frozen=True)
class Dispatch:
    event_type: str
    seq: int
    data: Ready | Message | Guild | GuildDelete | Channel | RoleChange | RoleDelete | None
    raw: dict[str, Any] = field(repr=False)


def parse_user(data: dict) -> User:
    return User(data["id"], data["username"], data.get("global_name"), data.get("bot", False))


def _member(data: dict | None) -> Member | None:
    return Member(data.get("nick"), tuple(data["roles"])) if data is not None else None


def parse_message(data: dict) -> Message:
    reference = data.get("message_reference")
    quoted = data.get("referenced_message")
    return Message(
        id=data["id"], channel_id=data["channel_id"], guild_id=data.get("guild_id"),
        author=parse_user(data["author"]), member=_member(data.get("member")),
        content=data["content"], timestamp=data["timestamp"], type=data["type"],
        mentions=tuple(Mention(parse_user(user), _member(user.get("member"))) for user in data["mentions"]),
        mention_roles=tuple(data["mention_roles"]), mention_everyone=data["mention_everyone"],
        attachments=tuple(Attachment(
            item["id"], item["filename"], item["size"], item["url"],
            item.get("content_type"), item.get("description"),
        ) for item in data["attachments"]),
        stickers=tuple(Sticker(item["id"], item["name"], item["format_type"])
                       for item in data.get("sticker_items", [])),
        message_reference=MessageReference(
            reference.get("message_id"), reference.get("channel_id"),
            reference.get("guild_id"), reference.get("type", 0),
        ) if reference is not None else None,
        referenced_message=parse_message(quoted) if quoted is not None else None, raw=data,
    )


def parse_role(data: dict) -> Role:
    return Role(data["id"], data["name"], int(data["permissions"]), data.get("tags", {}).get("bot_id"))


def parse_channel(data: dict) -> Channel:
    return Channel(data["id"], data.get("guild_id"), data.get("name"), data["type"], data.get("parent_id"))


def parse_guild(data: dict) -> Guild:
    # GUILD_CREATE also carries an unavailable guild with only its id.
    return Guild(
        data["id"], data.get("name"), data.get("owner_id"),
        tuple(parse_role(role) for role in data.get("roles", [])),
        tuple(parse_channel(channel) for channel in data.get("channels", [])),
        data.get("unavailable", False),
    )


def parse_dispatch(frame: dict) -> Dispatch:
    kind, body = frame["t"], frame["d"]
    data = None
    if kind == "READY":
        data = Ready(parse_user(body["user"]), body["session_id"], body["resume_gateway_url"],
                     tuple(guild["id"] for guild in body["guilds"]))
    elif kind == "MESSAGE_CREATE":
        data = parse_message(body)
    elif kind in {"GUILD_CREATE", "GUILD_UPDATE"}:
        data = parse_guild(body)
    elif kind == "GUILD_DELETE":
        data = GuildDelete(body["id"], body.get("unavailable", False))
    elif kind in {"CHANNEL_CREATE", "CHANNEL_UPDATE", "CHANNEL_DELETE"}:
        data = parse_channel(body)
    elif kind in {"GUILD_ROLE_CREATE", "GUILD_ROLE_UPDATE"}:
        data = RoleChange(body["guild_id"], parse_role(body["role"]))
    elif kind == "GUILD_ROLE_DELETE":
        data = RoleDelete(body["guild_id"], body["role_id"])
    return Dispatch(kind, frame["s"], data, frame)
