import asyncio
from contextlib import contextmanager
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from src.plugins.ai_chat.adapters.discord.background import background_agents, wake_source
from src.plugins.ai_chat.adapters.discord.notes import NOTES
from src.discord_api.http import RestClient
from src.plugins.ai_chat.adapters.discord.outbox import DiscordOutbox
from src.plugins.ai_chat.adapters.discord.renderer import render_plan
from src.plugins.ai_chat.adapters.discord.sender import DiscordSender
from src.plugins.ai_chat.adapters.discord.turns import DiscordTurns
from src.plugins.ai_chat.application.accounts import AccountServices
from src.plugins.ai_chat.application.background_delivery import present, present_wake
from src.plugins.ai_chat.delivery import DeliveryStore
from src.plugins.ai_chat.platform_types import ActorKey, EndpointKey
from tests.fake_discord import BOT, FakeDiscord, message
from tests.test_discord_adapter_inbox import InboxFixture
from tests.test_qq_official_turn_endtoend import OfficialTurnFixture, model_response


class DiscordWakeTests(InboxFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.logger = Mock()
        self.app = OfficialTurnFixture.application(self)
        self.app.sandbox_manager = self.app.media_library = None
        self.app.accounts = {}
        self.accepted = self.accept('MESSAGE_CREATE', message(mentions=[BOT]))
        self.endpoint = EndpointKey(self.account, 'group', 'TEST_GUILD/TEST_CHANNEL')
        deliveries = DeliveryStore(self.database, recover_interrupted=False)
        self.addCleanup(deliveries.close)
        outbox = DiscordOutbox(deliveries, admission=self.store.admitted)
        runtime = SimpleNamespace(store=self.store, outbox=outbox, sender=SimpleNamespace(wake=Mock()),
                                  services=SimpleNamespace(file_service=None))
        self.service = SimpleNamespace(runtime=runtime, app=self.app, token=self.token,
            clock=self.store.clock, calls=self.calls, notes=NOTES, render=render_plan,
            wake_source=wake_source, record_usage=AsyncMock())

    async def calls(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    async def assert_sent_to_channel(self, content):
        async def current():
            with self.store.transaction() as cursor:
                self.store.epoch_guard(cursor, self.token)
        delivery = self.rows('SELECT delivery_id FROM deliveries')[0]['delivery_id']
        async with FakeDiscord() as fake:
            rest = RestClient(fake.token, base_url=fake.base_url)
            sender = DiscordSender(self.account, self.token, self.service.runtime.outbox, self.ledger,
                rest=rest, database_calls=self.calls, ensure_current=current)
            try:
                result = await sender.send_delivery(delivery)
                self.assertEqual(result.status, 'committed')
                self.assertEqual(fake.requests[0]['path'], '/channels/TEST_CHANNEL/messages')
                self.assertEqual(fake.requests[0]['payload']['content'], content)
            finally:
                await sender.stop()
                await rest.aclose()

    async def test_wake_uses_system_member_and_discord_notes(self):
        inbound, actor = wake_source(self.service, self.endpoint, 'TEST_WAKE')
        self.assertEqual((actor.identity_kind, actor.native_user_id, inbound.platform_role),
                         ('group_member', 'container', 'member'))
        self.assertFalse(self.identity.host_owner(actor))
        requests = []
        async def completion(**kwargs):
            requests.append(kwargs)
            return model_response('TEST_WAKE_REPLY', [], kwargs)
        with patch('src.plugins.ai_chat.agent_loop._create_completion', new=completion):
            await present_wake(self.service, self.endpoint, 'TEST_WAKE', unit='TEST_UNIT')
        system = requests[0]['messages'][0]['content']
        self.assertIn(NOTES, system)
        self.assertNotIn('QQ 上这些话题绝对不能谈', system)
        self.assertEqual(self.rows('SELECT endpoint_key FROM delivery_plans'), [{'endpoint_key': self.endpoint.key}])

    async def test_dm_wake_uses_recorded_owner_not_channel(self):
        self.accept('MESSAGE_CREATE', message(id='TEST_DM', guild_id=None, channel_id='TEST_DM',
                                               author={'id': 'TEST_OWNER', 'username': 'TEST_OWNER'}))
        endpoint = EndpointKey(self.account, 'private', 'TEST_DM')
        self.identity.channels.pop('TEST_DM')
        self.identity.dm_peers.clear()
        for recorded_endpoint, recorded_actor in self.store.private_peers(self.token):
            self.identity.restore_private(recorded_endpoint, recorded_actor)
        inbound, actor = wake_source(self.service, endpoint, 'TEST_WAKE')
        self.assertEqual(actor, ActorKey(self.account, 'user', '', 'TEST_OWNER'))
        self.assertNotEqual(actor.native_user_id, endpoint.native_conversation_id)
        self.assertEqual(inbound.platform_role, 'member')

    async def test_wake_system_actor_cannot_change_group_model(self):
        inbound, _ = wake_source(self.service, self.endpoint, 'TEST_WAKE')
        runtime = self.service.runtime
        runtime.journal, runtime._calls, runtime._lease_calls = self.app.turn_journal, self.calls, self.calls
        runtime.services = AccountServices()
        consumer = DiscordTurns(runtime, self.token, self.app)
        @contextmanager
        def effect_scope(current):
            with self.store.transaction() as cursor:
                yield cursor
        life = SimpleNamespace(effect_scope=effect_scope, finish=AsyncMock(),
            handle=SimpleNamespace(canonical_message_id=self.accepted.ingested.canonical_message_id))
        with patch('src.plugins.ai_chat.adapters.discord.turns.begin_execution'):
            await consumer._execute_command(life, inbound, '/model other')
        self.assertIsNone(self.app.model_preferences.get_scope_default(self.endpoint.scope))
        self.assertIn('只有 bot 主人和群主、管理员能改', life.finish.await_args.kwargs['final_text'])

    async def test_stopped_wake_never_calls_model_or_enqueues(self):
        with self.store.transaction() as cursor:
            cursor.execute('INSERT INTO conversation_settings(scope_key,stopped,stop_generation) VALUES (?,TRUE,1)',
                           (self.endpoint.scope.key,))
        with patch('src.plugins.ai_chat.agent_loop._create_completion') as completion:
            with self.assertRaisesRegex(PermissionError, '会话已停止'):
                await present_wake(self.service, self.endpoint, 'TEST_WAKE')
        completion.assert_not_called()
        self.assertEqual(self.rows('SELECT * FROM delivery_plans'), [])

    async def test_vm_tool_wake_reaches_model_and_outbox(self):
        runtime = self.service.runtime
        runtime.jobs, runtime._calls = self.jobs, self.calls
        self.app.sandbox_manager = SimpleNamespace(backend='vm')
        service = background_agents(runtime, self.token, self.app)
        scope = SimpleNamespace(identity=SimpleNamespace(endpoint=self.endpoint), current=AsyncMock())
        session = service.vm_lifecycle.tool_session(scope)
        requests = []
        async def completion(**kwargs):
            requests.append(kwargs)
            return model_response('TEST_VM_WAKE_REPLY', [], kwargs)
        with patch('src.plugins.ai_chat.agent_loop._create_completion', new=completion):
            result = json.loads(await session.execute_tool('units_wake', {'text': 'TEST_VM_WAKE', 'unit': 'TEST_UNIT'}))
            self.assertTrue(result['accepted'])
            await asyncio.gather(*service.vm_lifecycle.wake_tasks)
        self.assertEqual(len(requests), 1, self.app.logger.exception.call_args_list)
        self.assertIn('TEST_VM_WAKE', str(requests[0]['messages']))
        self.assertEqual(self.rows('SELECT endpoint_key FROM delivery_plans'), [{'endpoint_key': self.endpoint.key}])
        await self.assert_sent_to_channel('TEST_VM_WAKE_REPLY')

    async def test_background_job_wake_reaches_model_and_outbox(self):
        runtime = self.service.runtime
        runtime.jobs, runtime._calls = self.jobs, self.calls
        self.app.sandbox_manager = SimpleNamespace(backend='vm')
        service = background_agents(runtime, self.token, self.app)
        route = self.rows('SELECT generation,route_epoch FROM qq_official_endpoints WHERE endpoint_key=?', (self.endpoint.key,))[0]
        source = {'account_key': self.account.key, 'endpoint_key': self.endpoint.key,
                  'actor_key': self.accepted.ingested.sender_actor_key, 'scope_key': self.endpoint.scope.key,
                  'source_execution_id': None, 'canonical_message_id': self.accepted.ingested.canonical_message_id,
                  'native_message_id': message()['id'], 'endpoint_generation': route['generation'], 'route_epoch': route['route_epoch']}
        with self.store.transaction() as cursor:
            row = service.store.submit(cursor, kind=service.kind, key='TEST_JOB', source=source,
                task='TEST_TASK', title='TEST_TITLE', profile='test')
        job = self.jobs.claim_due('TEST_WORKER', kinds=(service.kind,), now=int(self.store.clock()))[0]
        service.store.start(job.job_id)
        session = await service.session(row, job, AsyncMock())
        self.assertIn(NOTES, session.prompt)
        self.assertNotIn('QQ 上这些话题绝对不能谈', session.prompt)
        requests = []
        async def completion(**kwargs):
            requests.append(kwargs)
            return model_response('TEST_JOB_WAKE_REPLY', [], kwargs)
        with patch('src.plugins.ai_chat.agent_loop._create_completion', new=completion):
            result = json.loads(await session.execute_tool('units_wake', {'text': 'TEST_JOB_WAKE'}))
            self.assertTrue(result['accepted'])
            await asyncio.gather(*service.vm_lifecycle.wake_tasks)
        self.assertEqual(len(requests), 1, self.app.logger.exception.call_args_list)
        self.assertIn('TEST_JOB_WAKE', str(requests[0]['messages']))
        self.assertEqual(self.rows('SELECT endpoint_key FROM delivery_plans'), [{'endpoint_key': self.endpoint.key}])
        await self.assert_sent_to_channel('TEST_JOB_WAKE_REPLY')

    async def test_due_scheduled_turn_runs_model_and_advances(self):
        runtime = self.service.runtime
        runtime.jobs, runtime._calls = self.jobs, self.calls
        service = background_agents(runtime, self.token, self.app)
        source = {'account_key': self.account.key, 'endpoint_key': self.endpoint.key,
                  'actor_key': self.accepted.ingested.sender_actor_key, 'scope_key': self.endpoint.scope.key,
                  'source_execution_id': 'TEST_EXECUTION', 'profile': 'test',
                  'canonical_message_id': self.accepted.ingested.canonical_message_id,
                  'native_message_id': 'TEST_MESSAGE', 'endpoint_generation': 1, 'route_epoch': 1}
        route = self.rows('SELECT generation,route_epoch FROM qq_official_endpoints WHERE endpoint_key=?', (self.endpoint.key,))[0]
        source.update(endpoint_generation=route['generation'], route_epoch=route['route_epoch'])
        with self.store.transaction() as cursor:
            schedule = service.schedules.store.create(cursor, source, kind='turn', text='TEST_SCHEDULE', cron='0 * * * *')
        due = schedule['next_at']
        service.clock = lambda: due
        requests = []
        async def completion(**kwargs):
            requests.append(kwargs)
            return model_response('TEST_SCHEDULE_REPLY', [], kwargs)
        with patch('src.plugins.ai_chat.agent_loop._create_completion', new=completion):
            await service.schedules.tick()
        self.assertEqual(len(requests), 1, self.app.logger.warning.call_args_list)
        self.assertIn('TEST_SCHEDULE', str(requests[0]['messages']))
        self.assertIn(NOTES, requests[0]['messages'][0]['content'])
        row = self.rows('SELECT next_at,last_error FROM schedules WHERE id=?', (schedule['id'],))[0]
        self.assertGreater(row['next_at'], due)
        self.assertEqual(row['last_error'], '')
        self.assertEqual(self.rows('SELECT endpoint_key FROM delivery_plans'), [{'endpoint_key': self.endpoint.key}])
        await self.assert_sent_to_channel('TEST_SCHEDULE_REPLY')

    async def test_background_question_uses_real_source_and_discord_notes(self):
        from src.discord_api.events import parse_dispatch
        import json
        event = self.rows('SELECT * FROM qq_official_inbound_events WHERE inbox_id=?', (self.accepted.inbox_id,))[0]
        from src.plugins.ai_chat.application.background_agents import BackgroundAgents
        decoded = self.identity.decode(parse_dispatch(json.loads(event['payload_json'])), int(self.store.clock()))
        owner = BackgroundAgents.__new__(BackgroundAgents)
        owner.runtime, owner.clock, owner.token = self.service.runtime, self.service.clock, self.token
        owner.source_role = self.store.source_role
        route = self.rows('SELECT generation,route_epoch FROM qq_official_endpoints WHERE endpoint_key=?',
                          (decoded.endpoint.key,))[0]
        row = {'job_id': 7, 'profile': 'test', 'account_key': self.account.key,
               'endpoint_key': decoded.endpoint.key, 'actor_key': decoded.actor.key,
               'canonical_message_id': event['canonical_message_id'], 'scope_key': decoded.endpoint.scope.key,
               'native_message_id': decoded.native_message_id, 'conversation_generation': event['conversation_generation'],
               'endpoint_generation': route['generation'], 'route_epoch': route['route_epoch']}
        self.service.restore = owner.restore
        self.service.check = owner.check
        source = owner.restore(row)
        requests = []
        async def completion(**kwargs):
            requests.append(kwargs)
            return model_response('TEST_BACKGROUND_REPLY', [], kwargs)
        with patch('src.plugins.ai_chat.agent_loop._create_completion', new=completion):
            await present(self.service, row, question='TEST_QUESTION')
        system = requests[0]['messages'][0]['content']
        self.assertIn(NOTES, system)
        self.assertNotIn('QQ 上这些话题绝对不能谈', system)
        self.assertEqual(self.rows('SELECT endpoint_key FROM delivery_plans'), [{'endpoint_key': source.endpoint.key}])
        other = EndpointKey(self.account, 'group', 'TEST_GUILD/TEST_OTHER_CHANNEL')
        with self.assertRaises(PermissionError):
            await present(self.service, {**row, 'endpoint_key': other.key}, question='TEST_OTHER_QUESTION')
        self.assertEqual(self.rows('SELECT endpoint_key FROM delivery_plans'), [{'endpoint_key': source.endpoint.key}])
