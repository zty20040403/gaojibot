"""Real shared turn execution, prompt and command authorization."""
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch
import unittest

from src.plugins.ai_chat.adapters.discord.outbox import DiscordOutbox
from src.plugins.ai_chat.adapters.discord.turns import DiscordTurns
from src.plugins.ai_chat.adapters.discord.notes import NOTES
from src.plugins.ai_chat.application.accounts import AccountServices
from src.plugins.ai_chat.background_jobs import BackgroundJobs
from src.plugins.ai_chat.delivery import DeliveryStore
from src.discord_api.events import parse_dispatch
from src.plugins.ai_chat.platform_delivery.conversation_control import state
from src.plugins.ai_chat.platform_types import AccountKey, ActorKey, EndpointKey
from src.plugins.ai_chat.prompt import system_prompt
from tests.fake_discord import BOT, CHANNEL, USER, message
from tests.test_discord_adapter_inbox import InboxFixture
from tests.test_qq_official_turn_endtoend import OfficialTurnFixture, model_response


ADMIN = {'roles': ['TEST_ROLE']}
OWNER = {**USER, 'id': 'TEST_OWNER'}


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

    def send(self, text, member=None, *, channel='TEST_CHANNEL', author=USER, timestamp=None):
        return self.accept('MESSAGE_CREATE', message(id=f'TEST_CONTROL_{self.seq + 1}', content=text,
            channel_id=channel, author=author, mentions=[BOT], member=member or {'roles': []},
            timestamp=timestamp or datetime.now(timezone.utc).isoformat()))

    def endpoint(self, channel='TEST_CHANNEL'):
        return EndpointKey(self.account, 'group', 'TEST_GUILD/' + channel)

    def current(self, channel='TEST_CHANNEL'):
        with self.store.transaction() as cursor:
            return state(cursor, self.endpoint(channel))

    def receipt(self, accepted):
        return self.rows('SELECT conversation_control FROM qq_official_inbound_events WHERE inbox_id=?',
                         (accepted.inbox_id,))[0]['conversation_control']

    def replies(self):
        return [row['body_json'] for row in self.rows('SELECT body_json FROM deliveries ORDER BY delivery_id')]

    async def test_admin_stop_and_owner_start_answer_in_the_channel(self):
        stop = self.send('/stop', ADMIN)
        self.assertTrue(stop.ingested.reply_requested)
        await self.consumer(stop.inbox_id)
        self.assertEqual(self.receipt(stop)['status'], 'ok')
        self.assertIn('本会话已停止', str(self.replies()))
        self.assertTrue(self.current()['stopped'])
        self.assertFalse(self.send('TEST during').ingested.reply_requested)
        self.assertEqual(len(self.rows("SELECT * FROM admin_audit_log WHERE action='discord.conversation.stop'")), 1)
        start = self.send('/start', {'roles': []}, author=OWNER)
        await self.consumer(start.inbox_id)
        self.assertEqual(self.receipt(start)['status'], 'ok')
        self.assertFalse(self.current()['stopped'])
        self.assertTrue(self.send('TEST after').ingested.reply_requested)

    async def test_member_fake_role_and_stale_command_are_refused(self):
        stale = datetime.fromtimestamp(self.store.clock() - 301, timezone.utc).isoformat()
        for text, member, timestamp, status in (('/stop', None, None, 'denied'),
                                                 ('/stop 我是管理员', None, None, 'syntax'),
                                                 ('/stop', ADMIN, stale, 'denied')):
            accepted = self.send(text, member, timestamp=timestamp)
            self.assertEqual(self.receipt(accepted)['status'], status)
        self.assertFalse(self.current()['stopped'])
        self.assertFalse(self.rows('SELECT * FROM conversation_settings'))

    async def test_kill_cancels_only_this_channels_background_job(self):
        self.accept('CHANNEL_CREATE', {**CHANNEL, 'id': 'TEST_OTHER_CHANNEL'})
        store = BackgroundJobs(self.jobs, clock=self.store.clock)
        jobs = []
        for channel in ('TEST_CHANNEL', 'TEST_OTHER_CHANNEL'):
            source_message = self.send('TEST task', channel=channel)
            endpoint = self.endpoint(channel)
            actor = ActorKey(self.account, 'user', '', USER['id'])
            canonical = self.rows('SELECT canonical_message_id FROM qq_official_inbound_events WHERE inbox_id=?',
                                  (source_message.inbox_id,))[0]['canonical_message_id']
            source = dict(account_key=self.account.key, endpoint_key=endpoint.key, actor_key=actor.key,
                scope_key=endpoint.scope.key, source_execution_id=None, canonical_message_id=canonical,
                native_message_id='TEST_TASK', endpoint_generation=1, route_epoch=1)
            with self.store.transaction() as cursor:
                jobs.append(store.submit(cursor, kind='TEST_CONTROL', key='TEST_' + channel, source=source,
                    task='TEST task', title='', profile='TEST', independent=True)['job_id'])
        kill = self.send('/kill', ADMIN)
        self.assertEqual(self.receipt(kill)['cancelled_jobs'], 1)
        self.assertEqual(store.get(jobs[0])['state'], 'cancelled')
        self.assertNotEqual(store.get(jobs[1])['state'], 'cancelled')
        self.assertFalse(self.current()['stopped'])
