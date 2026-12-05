from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.discord_api.events import parse_dispatch
from src.plugins.ai_chat.adapters.discord.authority import DiscordIdentity
from src.plugins.ai_chat.adapters.discord.config import DiscordConfig, DiscordConfigurationError
from src.plugins.ai_chat.message_ir import EmoteNode, MediaNode, MentionNode, TextNode
from src.plugins.ai_chat.platform_types import AccountKey, ActorKey, EndpointKey
from tests.fake_discord import BOT, CHANNEL, GUILD, ROLE, USER, message


def dispatch(kind, data):
    return parse_dispatch({"op": 0, "s": 1, "t": kind, "d": data})


class ConfigTests(unittest.TestCase):
    def test_disabled_has_no_io_or_other_validation(self):
        with patch("os.open", side_effect=AssertionError("unexpected IO")):
            self.assertIsNone(DiscordConfig.from_env({
                "AI_DISCORD_TOKEN_FILE": "TEST_BAD_PATH", "AI_DISCORD_ENVIRONMENT": "TEST_BAD",
            }).load())

    def test_enabled_account_token_and_fixed_errors(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "TEST_TOKEN_FILE"
            path.write_text("TEST_SECRET\n")
            path.chmod(0o600)
            env = {"AI_DISCORD_ENABLED": "true", "AI_DISCORD_APP_ID": "TEST_APP",
                   "AI_DISCORD_ENVIRONMENT": "test", "AI_DISCORD_TOKEN_FILE": str(path),
                   "AI_DISCORD_OWNER_USER_IDS": "TEST_OWNER, TEST_OWNER, TEST_USER"}
            config = DiscordConfig.from_env(env)
            loaded = config.load()
            self.assertEqual(loaded.account, AccountKey("discord", "TEST_APP", "test"))
            self.assertEqual(loaded.token, "TEST_SECRET")
            self.assertEqual(loaded.owner_user_ids, ("TEST_OWNER", "TEST_USER"))
            self.assertNotIn("TEST_SECRET", repr(loaded))
            self.assertNotIn(str(path), repr(config))
            path.chmod(0o644)
            for changed in ({}, {"AI_DISCORD_TOKEN_FILE": str(path / "TEST_MISSING")},
                            {"AI_DISCORD_ENVIRONMENT": "TEST_INVALID"}):
                with self.assertRaises(DiscordConfigurationError) as error:
                    DiscordConfig.from_env({**env, **changed}).load()
                self.assertNotIn(str(path), str(error.exception))
                self.assertNotIn("TEST_SECRET", str(error.exception))
            path.chmod(0o600)
            path.write_text("TEST_SECRET TEST_INVALID")
            with self.assertRaises(DiscordConfigurationError):
                config.load()


class IdentityTests(unittest.TestCase):
    def setUp(self):
        self.account = AccountKey("discord", "TEST_APP", "test")
        self.identity = DiscordIdentity(self.account, ("TEST_OWNER",), "TEST_BOT")
        self.everyone = {"id": "TEST_GUILD", "name": "TEST_EVERYONE", "permissions": "0"}
        self.guild = {**GUILD, "owner_id": "TEST_GUILD_OWNER", "roles": [self.everyone, ROLE], "channels": [CHANNEL]}
        self.identity.update(dispatch("GUILD_CREATE", self.guild))

    def decode(self, **kwargs):
        return self.identity.decode(dispatch("MESSAGE_CREATE", message(**kwargs)), 2000000000)

    def test_channel_identity_admission_and_isolation(self):
        item = self.decode(member={"nick": "TEST_NICK", "roles": []})
        self.assertEqual(item.endpoint, EndpointKey(self.account, "group", "TEST_GUILD/TEST_CHANNEL"))
        self.assertEqual(item.actor, ActorKey(self.account, "user", "", "TEST_USER"))
        self.assertEqual((item.event_id, item.platform_role, item.sender_display), (None, "member", "TEST_NICK"))
        self.assertTrue(self.identity.admitted(item.endpoint))
        self.assertTrue(self.identity.admitted(item.endpoint, item.actor))
        self.assertFalse(self.identity.host_owner(item.actor))
        other = ActorKey(AccountKey("discord", "TEST_OTHER_APP", "test"), "user", "", "TEST_USER")
        self.assertFalse(self.identity.admitted(item.endpoint, other))
        self.assertFalse(self.identity.admitted(item.endpoint, ActorKey(self.account, "bot", "", "TEST_BOT")))
        self.assertIsNone(self.decode(channel_id="TEST_UNKNOWN"))
        for channel_type in (10, 11, 12, 15):
            self.identity.update(dispatch("CHANNEL_CREATE", {**CHANNEL, "type": channel_type}))
            self.assertIsNone(self.decode())
            self.assertFalse(self.identity.admitted(item.endpoint))
        self.identity.update(dispatch("GUILD_DELETE", {"id": "TEST_GUILD"}))
        self.assertIsNone(self.decode())

    def test_same_native_user_is_global_within_account_not_across_accounts_or_platforms(self):
        self.identity.update(dispatch('CHANNEL_CREATE', {**CHANNEL, 'id': 'TEST_OTHER_CHANNEL'}))
        first = self.decode(channel_id='TEST_CHANNEL')
        second = self.decode(channel_id='TEST_OTHER_CHANNEL')
        self.assertEqual(first.actor, second.actor)
        self.assertNotEqual(first.endpoint, second.endpoint)
        other = ActorKey(AccountKey('discord', 'TEST_OTHER_APP', 'test'), 'user', '', 'TEST_USER')
        qq = ActorKey(AccountKey('qq-official', 'TEST_APP', 'test'), 'group_member', 'TEST_GUILD/TEST_CHANNEL', 'TEST_USER')
        self.assertNotEqual(first.actor, other)
        self.assertNotEqual(first.actor, qq)
        self.assertNotEqual(first.endpoint, EndpointKey(qq.account, 'group', first.endpoint.native_conversation_id))

    def test_system_member_is_unprivileged_and_bound_to_its_channel(self):
        endpoint = EndpointKey(self.account, 'group', 'TEST_GUILD/TEST_CHANNEL')
        system = ActorKey(self.account, 'group_member', endpoint.native_conversation_id, 'container')
        self.assertEqual(self.identity.system_actor(endpoint), system)
        self.assertTrue(system.matches_endpoint(endpoint))
        self.assertTrue(self.identity.admitted(endpoint, system))
        self.assertFalse(self.identity.host_owner(system))
        self.assertFalse(system.matches_endpoint(EndpointKey(self.account, 'group', 'TEST_GUILD/TEST_OTHER')))
        self.assertFalse(system.matches_endpoint(EndpointKey(self.account, 'private', 'TEST_CHANNEL')))
        forged = ActorKey(self.account, 'group_member', endpoint.native_conversation_id, 'TEST_OTHER')
        self.assertFalse(self.identity.admitted(endpoint, forged))

    def test_dm_owner_only_and_actual_peer(self):
        dm = {"guild_id": None, "channel_id": "TEST_DM_CHANNEL"}
        self.assertIsNone(self.decode(**dm))
        item = self.decode(**dm, author={**USER, "id": "TEST_OWNER"})
        self.assertEqual(item.endpoint.native_conversation_id, "TEST_DM_CHANNEL")
        self.assertEqual(item.endpoint.kind, "private")
        self.assertEqual(item.actor.native_user_id, "TEST_OWNER")
        self.assertTrue(self.identity.host_owner(item.actor))
        self.assertTrue(self.identity.admitted(item.endpoint, item.actor))
        self.assertEqual(self.identity.system_actor(item.endpoint), item.actor)
        self.assertFalse(self.identity.admitted(item.endpoint, ActorKey(self.account, "user", "", "TEST_USER")))
        self.assertIsNone(self.decode(**dm, author=BOT))
        self.identity.update(dispatch("CHANNEL_DELETE", {"id": "TEST_DM_CHANNEL", "type": 1}))
        self.assertFalse(self.identity.admitted(item.endpoint))

    def test_authenticated_roles_rechecked_after_updates_and_restart(self):
        raw = message(member={"nick": None, "roles": ["TEST_ROLE"], "permissions": "8"})
        event = dispatch("MESSAGE_CREATE", raw)
        self.assertEqual(self.identity.decode(event, 2000000000).platform_role, "admin")
        self.assertFalse(self.identity.host_owner(ActorKey(self.account, "user", "", "TEST_USER")))
        self.identity.update(dispatch("GUILD_ROLE_UPDATE", {"guild_id": "TEST_GUILD", "role": {**ROLE, "permissions": "0"}}))
        self.assertEqual(self.identity.role(event.data), "member")
        self.identity.update(dispatch("GUILD_ROLE_DELETE", {"guild_id": "TEST_GUILD", "role_id": "TEST_ROLE"}))
        self.assertEqual(self.identity.role(event.data), "")
        restarted = DiscordIdentity(self.account, ("TEST_OWNER",), "TEST_BOT")
        self.assertIsNone(restarted.decode(event, 2000000000))
        restarted.update(dispatch("GUILD_CREATE", self.guild))
        self.assertEqual(restarted.decode(event, 2000000000).platform_role, "admin")
        owner = self.decode(author={**USER, "id": "TEST_GUILD_OWNER"}, member={"nick": None, "roles": []})
        self.assertEqual(owner.platform_role, "owner")
        self.assertFalse(self.identity.host_owner(owner.actor))
        forged = self.decode(member={"nick": None, "roles": [], "permissions": "8"})
        self.assertEqual(forged.platform_role, "member")
        self.assertEqual(self.decode().platform_role, "")

    def test_member_change_revokes_cached_admission_and_old_role_evidence(self):
        old = dispatch('MESSAGE_CREATE', message(member={'nick': None, 'roles': ['TEST_ROLE']}))
        inbound = self.identity.decode(old, 2000000000)
        self.assertEqual(self.identity.role(old.data), 'admin')
        self.identity.update(dispatch('GUILD_MEMBER_UPDATE', {'guild_id': 'TEST_GUILD', 'user': USER}))
        self.assertFalse(self.identity.admitted(inbound.endpoint, inbound.actor))
        self.assertEqual(self.identity.role(old.data), '')
        self.decode(member={'nick': None, 'roles': []})
        self.assertTrue(self.identity.admitted(inbound.endpoint, inbound.actor))
        self.assertEqual(self.identity.role(old.data), '')
        self.identity.update(dispatch('GUILD_MEMBER_REMOVE', {'guild_id': 'TEST_GUILD', 'user': USER}))
        self.assertFalse(self.identity.admitted(inbound.endpoint, inbound.actor))

    def test_body_mentions_attachments_replies_and_bot_filter(self):
        # Discord's protocol grammar only accepts numeric IDs in native markup.
        numeric = str(10**18)
        item = self.decode(content=f"TEST_TEXT <@{numeric}> <:TEST_EMOJI:{numeric}> <@TEST_USER>",
                           mentions=[{**USER, "id": numeric}, BOT],
                           attachments=[{"id": "TEST_FILE", "filename": "TEST_IMAGE", "size": 3,
                                         "url": "https://example.invalid/TEST_FILE", "content_type": "image/png"}],
                           message_reference={"message_id": "TEST_REPLY", "channel_id": "TEST_CHANNEL", "guild_id": "TEST_GUILD"})
        self.assertEqual([type(n) for n in item.body.nodes],
                         [TextNode, MentionNode, TextNode, EmoteNode, TextNode, MediaNode])
        self.assertEqual(item.body.nodes[1].native_user_id, numeric)
        self.assertIn("<@TEST_USER>", item.body.nodes[4].text)
        self.assertEqual(item.body.nodes[-1].media_kind, "image")
        self.assertTrue(item.mentions_bot)
        self.assertEqual(item.reply_to_native_message_id, "TEST_REPLY")
        self.assertIsNone(self.decode(message_reference={"message_id": "TEST_REPLY", "channel_id": "TEST_OTHER"}).reply_to_native_message_id)
        self.assertIsNone(self.decode(message_reference={"message_id": "TEST_REPLY", "channel_id": "TEST_CHANNEL", "guild_id": "TEST_OTHER"}).reply_to_native_message_id)
        self.assertIsNone(self.decode(author=BOT))
        self.assertIsNone(self.decode(author={**USER, "id": "TEST_BOT"}))
        self.assertIsNone(self.decode(author={**USER, "bot": True}))

    def test_lifecycle_and_missing_evidence(self):
        self.identity.update(dispatch("GUILD_UPDATE", {"id": "TEST_GUILD", "name": "TEST_NAME"}))
        self.assertEqual(self.decode(member={"nick": None, "roles": ["TEST_ROLE"]}).platform_role, "admin")
        self.identity.update(dispatch("GUILD_CREATE", {"id": "TEST_GUILD", "unavailable": True}))
        self.assertIsNone(self.decode())
        self.identity.update(dispatch("READY", {"user": BOT, "session_id": "TEST_SESSION",
                                                "resume_gateway_url": "wss://example.invalid/TEST_GATEWAY", "guilds": []}))
        self.assertIsNone(self.decode())


if __name__ == "__main__":
    unittest.main()
