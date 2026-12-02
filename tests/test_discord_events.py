from dataclasses import FrozenInstanceError
import unittest

from tests.fake_discord import CHANNEL, GUILD, ROLE, USER, message
from src.discord_api import (
    Channel, Guild, GuildDelete, Message, Ready, RoleChange, RoleDelete, parse_dispatch,
)
from src.discord_api.events import parse_message


class DiscordEventTests(unittest.TestCase):
    def dispatch(self, kind, body):
        return parse_dispatch({"op": 0, "s": 42, "t": kind, "d": body})

    def test_message_fields_and_raw(self):
        quoted = message(id="TEST_QUOTED", content="TEST_QUOTED_CONTENT")
        data = message(
            type=19, member={"nick": "TEST_NICK", "roles": ["TEST_ROLE"]},
            mentions=[{**USER, "member": {"nick": "TEST_MENTION_NICK", "roles": []}}],
            mention_roles=["TEST_ROLE"], mention_everyone=True,
            attachments=[{"id": "TEST_ATTACHMENT", "filename": "TEST_FILE.png", "size": 123,
                          "url": "https://example.invalid/TEST_FILE", "content_type": "image/png", "description": "TEST_ALT"}],
            sticker_items=[{"id": "TEST_STICKER", "name": "TEST_STICKER_NAME", "format_type": 2}],
            message_reference={"message_id": "TEST_QUOTED", "channel_id": "TEST_CHANNEL", "guild_id": "TEST_GUILD"},
            referenced_message=quoted,
        )
        event = self.dispatch("MESSAGE_CREATE", data)
        item = event.data
        self.assertIsInstance(item, Message)
        self.assertEqual(item.id, "TEST_MESSAGE")
        self.assertEqual(item.guild_id, "TEST_GUILD")
        self.assertEqual(item.member.nick, "TEST_NICK")
        self.assertEqual(item.member.roles, ("TEST_ROLE",))
        self.assertEqual(item.author.global_name, "TEST_DISPLAY")
        self.assertEqual(item.mentions[0].member.nick, "TEST_MENTION_NICK")
        self.assertEqual(item.mentions[0].user.id, "TEST_USER")
        self.assertTrue(item.mention_everyone)
        self.assertEqual(item.attachments[0].description, "TEST_ALT")
        self.assertEqual(item.attachments[0].size, 123)
        self.assertEqual(item.stickers[0].format_type, 2)
        self.assertEqual(item.message_reference.message_id, item.referenced_message.id)
        self.assertEqual(item.referenced_message.content, "TEST_QUOTED_CONTENT")
        self.assertIs(item.raw, data)
        self.assertEqual(event.seq, 42)
        with self.assertRaises(FrozenInstanceError):
            item.content = "TEST_CHANGED"

    def test_dm_optional_and_deleted_reply(self):
        data = message(referenced_message=None, message_reference={"message_id": "TEST_DELETED"})
        del data["guild_id"]
        item = parse_message(data)
        self.assertIsNone(item.guild_id)
        self.assertIsNone(item.member)
        self.assertIsNone(item.referenced_message)
        self.assertIsNone(item.message_reference.guild_id)
        self.assertEqual(item.attachments, ())
        self.assertEqual(item.stickers, ())
        self.assertFalse(item.author.bot)

    def test_ready_and_resumed(self):
        event = self.dispatch("READY", {"user": USER, "session_id": "TEST_SESSION", "guilds": [{"id": "TEST_GUILD"}],
                                        "resume_gateway_url": "wss://example.invalid/TEST_GATEWAY"})
        self.assertIsInstance(event.data, Ready)
        self.assertEqual(event.data.guilds, ("TEST_GUILD",))
        self.assertIsNone(self.dispatch("RESUMED", {}).data)

    def test_guild_channel_and_role_lifecycle(self):
        for kind in ("GUILD_CREATE", "GUILD_UPDATE"):
            event = self.dispatch(kind, {**GUILD, "channels": [CHANNEL]})
            self.assertIsInstance(event.data, Guild)
            self.assertEqual(event.data.roles[0].permissions, 8)
            self.assertEqual(event.data.channels[0].id, "TEST_CHANNEL")
        unavailable = self.dispatch("GUILD_CREATE", {"id": "TEST_GUILD", "unavailable": True}).data
        self.assertTrue(unavailable.unavailable)
        self.assertIsNone(unavailable.owner_id)
        for temporary in (True, False):
            deleted = self.dispatch("GUILD_DELETE", {"id": "TEST_GUILD", "unavailable": temporary}).data
            self.assertIsInstance(deleted, GuildDelete)
            self.assertEqual(deleted.unavailable, temporary)
        self.assertFalse(self.dispatch("GUILD_DELETE", {"id": "TEST_GUILD"}).data.unavailable)
        for kind in ("CHANNEL_CREATE", "CHANNEL_UPDATE", "CHANNEL_DELETE"):
            self.assertIsInstance(self.dispatch(kind, CHANNEL).data, Channel)
        for kind in ("GUILD_ROLE_CREATE", "GUILD_ROLE_UPDATE"):
            role = self.dispatch(kind, {"guild_id": "TEST_GUILD", "role": ROLE}).data
            self.assertIsInstance(role, RoleChange)
            self.assertEqual(role.role.bot_id, "TEST_BOT")
        self.assertIsInstance(self.dispatch("GUILD_ROLE_DELETE", {"guild_id": "TEST_GUILD", "role_id": "TEST_ROLE"}).data,
                              RoleDelete)

    def test_unknown_dispatch_is_not_interpreted_but_retains_raw(self):
        frame = {"op": 0, "s": 43, "t": "TEST_UNKNOWN", "d": {"test": "TEST_RAW"}}
        event = parse_dispatch(frame)
        self.assertIsNone(event.data)
        self.assertIs(event.raw, frame)
