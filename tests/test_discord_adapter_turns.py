"""Real shared turn execution, prompt and command authorization."""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch
import unittest

from src.plugins.ai_chat.adapters.discord.outbox import DiscordOutbox
from src.plugins.ai_chat.adapters.discord.turns import DiscordTurns
from src.plugins.ai_chat.adapters.discord.notes import NOTES
from src.plugins.ai_chat.application.accounts import AccountServices
from src.plugins.ai_chat.delivery import DeliveryStore
from src.discord_api.events import parse_dispatch
from src.plugins.ai_chat.platform_types import AccountKey, EndpointKey
from src.plugins.ai_chat.prompt import system_prompt
from tests.fake_discord import BOT, USER, message
from tests.test_discord_adapter_inbox import InboxFixture
from tests.test_qq_official_turn_endtoend import OfficialTurnFixture, model_response


class DiscordTurnTests(InboxFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.logger = Mock()
        self.app = OfficialTurnFixture.application(self)
        self.app.settings = replace(self.app.settings, system_prompt='', style_examples='')
        self.deliveries = DeliveryStore(self.database, recover_interrupted=False)
        self.addCleanup(self.deliveries.close)
        self.outbox = DiscordOutbox(self.deliveries, admission=self.store.admitted)
        self.runtime = SimpleNamespace(store=self.store, outbox=self.outbox, journal=self.app.turn_journal,
            _calls=self.calls, _lease_calls=self.calls, services=AccountServices(), sender=SimpleNamespace(wake=Mock()),
            _stopping=False, authenticated=True, logger=self.logger)
        self.consumer = DiscordTurns(self.runtime, self.token, self.app)

    async def calls(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    async def test_foreground_prompt_and_tool_catalog_have_no_qq_rules(self):
        requests = []
        async def completion(**kwargs):
            requests.append(kwargs)
            return model_response('TEST_DISCORD_REPLY', [], kwargs)
        with patch('src.plugins.ai_chat.agent_loop._create_completion', new=completion):
            accepted = self.accept('MESSAGE_CREATE', message(id='TEST_FOREGROUND', mentions=[BOT]))
            result = await self.consumer(accepted.inbox_id)
        self.assertEqual(result['status'], 'handed_off')
        self.assertEqual(len(requests), 1)
        system = next(m['content'] for m in requests[0]['messages'] if m['role'] == 'system')
        self.assertEqual(system, system_prompt('', examples='', notes=NOTES))
        for token in ('QQ', '两分钟', '2 分钟', 'openid'):
            self.assertNotIn(token, system)
        tools = {t['function']['name'] for t in requests[0]['tools']}
        self.assertFalse(tools & {'voice_call', 'recall_message', 'reply_with_voice', 'send_forward_summary'})
        self.assertEqual(self.rows('SELECT state FROM qq_official_turn_executions'), [{'state': 'handed_off'}])
        self.assertEqual(self.rows('SELECT target_platform FROM deliveries'), [{'target_platform': 'discord'}])

    async def test_group_model_admin_is_not_host_owner_and_forged_permissions_fail(self):
        for index, member in enumerate(({'roles': [], 'permissions': '8'}, {'roles': ['TEST_UNKNOWN']}, {'roles': ['TEST_ROLE']})):
            accepted = self.accept('MESSAGE_CREATE', message(id=f'TEST_MODEL_{index}', content='/model other',
                mentions=[BOT], member=member))
            await self.consumer(accepted.inbox_id)
            row = self.rows('SELECT endpoint_key FROM qq_official_inbound_events WHERE inbox_id=?', (accepted.inbox_id,))[0]
            selected = self.app.model_preferences.get_scope_default(EndpointKey.parse(row['endpoint_key']).scope)
            self.assertEqual(selected, 'other' if index == 2 else None)
        self.assertFalse(self.identity.host_owner(self.identity.decode(
            parse_dispatch({
                'op': 0, 't': 'MESSAGE_CREATE', 's': 99, 'd': message(member={'roles': ['TEST_ROLE']})}),
            int(self.store.clock())).actor))

    async def test_dm_author_is_user_not_channel_and_owner_prompt_marker(self):
        captured = []
        async def completion(**kwargs):
            captured.append(kwargs)
            return model_response('TEST_DM_REPLY', [], kwargs)
        with patch('src.plugins.ai_chat.agent_loop._create_completion', new=completion):
            accepted = self.accept('MESSAGE_CREATE', message(id='TEST_DM', guild_id=None, channel_id='TEST_DM_CHANNEL',
                author={**USER, 'id': 'TEST_OWNER'}))
            await self.consumer(accepted.inbox_id)
        self.assertIn('（主人）', str(captured[0]['messages']))
        self.assertNotEqual(self.rows('SELECT sender_actor_key FROM messages WHERE native_message_id=?', ('TEST_DM',))[0]['sender_actor_key'], 'TEST_DM_CHANNEL')
        self.assertEqual(AccountKey.parse(self.token.account_key).platform, 'discord')
