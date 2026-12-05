"""Authenticated Discord metadata and account-local authority."""
from __future__ import annotations

from dataclasses import replace

from src.discord_api.events import Channel, Dispatch, Guild, GuildDelete, Message, Ready, RoleChange, RoleDelete
from ...platform_types import AccountKey, ActorKey, EndpointKey


class DiscordIdentity:
    def __init__(self, account: AccountKey, owner_user_ids: tuple[str, ...], bot_user_id: str):
        if account.platform != "discord" or not bot_user_id.strip():
            raise ValueError("Discord identity requires a Discord account and verified bot")
        self.account = account
        self.owner_user_ids = frozenset(owner_user_ids)
        self.bot_user_id = bot_user_id
        self.guilds: dict[str, Guild] = {}
        self.channels: dict[str, Channel] = {}
        self.dm_peers: dict[str, str] = {}
        self.members: dict[str, set[str]] = {}
        self.member_roles: dict[tuple[str, str], tuple[str, ...] | None] = {}

    def update(self, dispatch: Dispatch) -> None:
        """Consume authenticated Gateway lifecycle dispatches, never message raw fields."""
        kind, data = dispatch.event_type, dispatch.data
        if kind == "READY" and isinstance(data, Ready):
            if data.user.id != self.bot_user_id:
                raise ValueError("Discord READY identity does not match verified bot")
            self.guilds.clear()
            self.channels.clear()
            self.dm_peers.clear()
            self.members.clear()
            self.member_roles.clear()
        elif kind in {"GUILD_CREATE", "GUILD_UPDATE"} and isinstance(data, Guild):
            if data.unavailable:
                self._remove_guild(data.id)
                return
            old = self.guilds.get(data.id)
            payload = dispatch.raw.get("d", {})
            if kind == "GUILD_UPDATE" and old:
                data = replace(data, owner_id=data.owner_id or old.owner_id,
                               roles=data.roles if "roles" in payload else old.roles,
                               channels=data.channels if "channels" in payload else old.channels)
            self.guilds[data.id] = data
            if kind == "GUILD_CREATE" or "channels" in payload:
                if kind == "GUILD_CREATE":
                    self.member_roles = {key: roles for key, roles in self.member_roles.items() if key[0] != data.id}
                for channel_id, channel in list(self.channels.items()):
                    if channel.guild_id == data.id:
                        self.channels.pop(channel_id)
                        self.members.pop(channel_id, None)
                for channel in data.channels:
                    self.channels[channel.id] = replace(channel, guild_id=data.id)
        elif kind == "GUILD_DELETE" and isinstance(data, GuildDelete):
            self._remove_guild(data.id)
        elif kind in {"CHANNEL_CREATE", "CHANNEL_UPDATE", "CHANNEL_DELETE"} and isinstance(data, Channel):
            self.members.pop(data.id, None)
            self.dm_peers.pop(data.id, None)
            if kind == "CHANNEL_DELETE":
                self.channels.pop(data.id, None)
            elif data.guild_id is None or data.guild_id in self.guilds:
                self.channels[data.id] = data
        elif kind in {"GUILD_MEMBER_REMOVE", "GUILD_MEMBER_UPDATE"}:
            payload = dispatch.raw.get("d", {})
            guild_id = payload.get("guild_id")
            user_id = payload.get("user", {}).get("id")
            if guild_id in self.guilds and user_id:
                self.member_roles.pop((guild_id, user_id), None)
                for channel_id, channel in self.channels.items():
                    if channel.guild_id == guild_id:
                        self.members.get(channel_id, set()).discard(user_id)
        elif kind in {"GUILD_ROLE_CREATE", "GUILD_ROLE_UPDATE", "GUILD_ROLE_DELETE"}:
            if isinstance(data, (RoleChange, RoleDelete)) and data.guild_id in self.guilds:
                guild = self.guilds[data.guild_id]
                role_id = data.role.id if isinstance(data, RoleChange) else data.role_id
                roles = tuple(role for role in guild.roles if role.id != role_id)
                if isinstance(data, RoleChange):
                    roles += (data.role,)
                self.guilds[data.guild_id] = replace(guild, roles=roles)

    def _remove_guild(self, guild_id: str) -> None:
        self.guilds.pop(guild_id, None)
        self.member_roles = {key: roles for key, roles in self.member_roles.items() if key[0] != guild_id}
        for channel_id, channel in list(self.channels.items()):
            if channel.guild_id == guild_id:
                self.channels.pop(channel_id)
                self.members.pop(channel_id, None)

    def admitted(self, endpoint: EndpointKey, actor: ActorKey | None = None) -> bool:
        if endpoint.account != self.account:
            return False
        channel = self.channels.get(endpoint.native_conversation_id.rsplit('/', 1)[-1])
        if not channel or (channel.type, endpoint.kind) not in {(0, "group"), (1, "private")}:
            return False
        if channel.type == 0 and (channel.guild_id not in self.guilds
                or endpoint.native_conversation_id != channel.guild_id + '/' + channel.id):
            return False
        if actor is None:
            return True
        if (endpoint.kind == 'group' and actor.identity_kind == 'group_member'
                and actor.native_user_id == 'container'):
            return actor.matches_endpoint(endpoint)
        if actor.account != self.account or actor.identity_kind != "user" or actor.identity_namespace:
            return False
        if endpoint.kind == "private":
            return self.host_owner(actor) and self.dm_peers.get(channel.id) == actor.native_user_id
        return actor.native_user_id in self.members.get(channel.id, set())

    def restore_private(self, endpoint: EndpointKey, actor: ActorKey) -> None:
        if endpoint.kind == 'private' and actor.matches_endpoint(endpoint) and self.host_owner(actor):
            channel_id = endpoint.native_conversation_id
            self.channels[channel_id] = Channel(channel_id, None, None, 1, None)
            self.dm_peers[channel_id] = actor.native_user_id

    def system_actor(self, endpoint: EndpointKey) -> ActorKey:
        if endpoint.kind == 'group':
            return ActorKey(self.account, 'group_member', endpoint.native_conversation_id, 'container')
        peer = self.dm_peers.get(endpoint.native_conversation_id)
        if peer is None:
            raise PermissionError('discord_dm_peer_unavailable')
        return ActorKey(self.account, 'user', '', peer)

    def host_owner(self, actor: ActorKey) -> bool:
        return (actor.account == self.account and actor.identity_kind == "user"
                and not actor.identity_namespace and actor.native_user_id in self.owner_user_ids)

    def owner_for_actor(self, cursor, endpoint: EndpointKey, actor: ActorKey) -> ActorKey | None:
        return actor if self.host_owner(actor) else None

    def role(self, message: Message) -> str:
        """Recheck authenticated message member roles against the current guild cache."""
        channel = self.channels.get(message.channel_id)
        guild = self.guilds.get(message.guild_id or "")
        if (not channel or channel.type != 0 or channel.guild_id != message.guild_id or not guild
                or not message.member or message.author.bot or message.author.id == self.bot_user_id
                or message.author.id not in self.members.get(message.channel_id, set())
                or self.member_roles.get((message.guild_id, message.author.id)) != message.member.roles):
            return ""
        if message.author.id == guild.owner_id:
            return "owner"
        roles = {role.id: role for role in guild.roles}
        ids = {guild.id, *message.member.roles}
        if not ids <= roles.keys():
            return ""
        return "admin" if any(roles[role_id].permissions & 8 for role_id in ids) else "member"

    def decode(self, dispatch: Dispatch, now: int):
        from .codec import decode_message
        return decode_message(dispatch, self, now)
