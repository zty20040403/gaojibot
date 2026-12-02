"""Discord's protocol only; callers own startup, persistence and delivery policy."""

from .errors import DiscordAPIError, GatewayClosed, GatewayError
from .events import (
    Attachment, Channel, Dispatch, Guild, GuildDelete, GuildSummary, Member,
    Mention, Message, MessageReference, Ready, Role, RoleChange, RoleDelete,
    Sticker, User, parse_dispatch,
)
from .gateway import INTENTS, GatewayConnection, GatewaySession
from .http import RestClient, Upload

__all__ = [
    "Attachment", "Channel", "DiscordAPIError", "Dispatch", "GatewayClosed",
    "GatewayConnection", "GatewayError", "GatewaySession", "Guild", "GuildDelete",
    "GuildSummary", "INTENTS", "Member", "Mention", "Message", "MessageReference",
    "Ready", "RestClient", "Role", "RoleChange", "RoleDelete", "Sticker", "Upload",
    "User", "parse_dispatch",
]
