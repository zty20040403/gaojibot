"""Fake Discord Gateway/REST through real shared storage, turns and sender."""
import asyncio
import base64
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from src.discord_api.gateway import GatewayConnection
from src.discord_api.http import RestClient
from src.plugins.ai_chat.adapters.discord.config import DiscordConfig, LoadedDiscordConfig
from src.plugins.ai_chat.adapters.discord.runtime import DiscordRuntime
from src.plugins.ai_chat.application.accounts import AccountRuntime
from src.plugins.ai_chat.storage.jobs import DurableJobStore
from src.plugins.ai_chat.workers.durable_jobs import DurableJobWorker
from src.plugins.ai_chat.media.content_reader import DownloadedContent
from src.plugins.ai_chat.platform_types import AccountKey, ActorKey, EndpointKey
from src.plugins.ai_chat.platform_delivery.executions import ExecutionError
from tests.fake_discord import BOT, USER, FakeDiscord, message
from tests.postgres_fixture import postgres_for_test
from tests.test_qq_official_turn_endtoend import OfficialTurnFixture, model_response


class DiscordEndToEndTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.database = postgres_for_test(self)
        self.logger = Mock()
        self.app = OfficialTurnFixture.application(self)
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.app.state_dir = Path(temporary.name)
        self.app.sandbox_manager = self.app.media_library = None
        self.app.accounts = {}
        self.app.job_store = DurableJobStore(self.database)
        self.addCleanup(self.app.job_store.close)
        self.app.job_worker = DurableJobWorker(self.app.job_store, logger=self.logger,
                                               concurrency=8, per_scope_limit=1, poll_seconds=0.1)
        catalog = self.app.model_catalog
        profile = catalog.profiles[0]
        self.app.model_catalog = type(catalog)({profile.name: replace(profile, capabilities=replace(profile.capabilities, vision=True))}, default_profile=profile.name)
        self.config = Mock(load=Mock(return_value=LoadedDiscordConfig(AccountKey('discord', 'TEST_APP', 'test'), 'TEST_BOT_TOKEN', ('TEST_OWNER',))))

    async def asyncSetUp(self):
        task = asyncio.create_task(self.app.job_worker.run_forever())
        async def stop_worker():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.addAsyncCleanup(stop_worker)

    async def wait_for(self, predicate):
        async with asyncio.timeout(10):
            while not predicate():
                await asyncio.sleep(0.02)

    def rows(self, sql, args=()):
        connection = self.database.store_connection()
        try:
            return [dict(r) for r in connection.execute(sql, args).fetchall()]
        finally:
            connection.close()

    async def open(self, fake, reader=None):
        def register(runtime):
            self.app.accounts[runtime.loaded.account.key] = AccountRuntime(runtime, runtime.outbox, runtime.services)
        runtime = DiscordRuntime(self.config, self.database, application=self.app, logger=self.logger,
            on_initialized=register, rest_factory=lambda token: RestClient(token, base_url=fake.base_url), cache_reader=reader,
            gateway_factory=lambda token, **kwargs: GatewayConnection(token, gateway_url=fake.gateway_url, **kwargs))
        self.addAsyncCleanup(runtime.stop)
        await runtime.start()
        return runtime

    async def test_channel_reply_dm_and_saved_gateway_resume(self):
        async def completion(**kwargs):
            return model_response('TEST_REPLY', [], kwargs)
        with patch('src.plugins.ai_chat.agent_loop._create_completion', new=completion):
            async with FakeDiscord() as fake:
                runtime = await self.open(fake)
                await fake.emit('MESSAGE_CREATE', message(id='TEST_MENTION', mentions=[BOT]))
                await self.wait_for(lambda: len(self.rows("SELECT * FROM deliveries WHERE status='committed'")) == 1)
                sent = self.rows("SELECT native_message_id FROM deliveries WHERE status='committed'")[0]['native_message_id']
                await fake.emit('MESSAGE_CREATE', message(id='TEST_REPLY_TO_BOT', message_reference={
                    'message_id': sent, 'channel_id': 'TEST_CHANNEL', 'guild_id': 'TEST_GUILD'}))
                await self.wait_for(lambda: len(self.rows("SELECT * FROM deliveries WHERE status='committed'")) == 2)
                await fake.emit('MESSAGE_CREATE', message(id='TEST_DM', guild_id=None, channel_id='TEST_DM_CHANNEL', author={**USER, 'id': 'TEST_OWNER'}))
                await self.wait_for(lambda: len(self.rows("SELECT * FROM deliveries WHERE status='committed'")) == 3)
                checkpoint = runtime.store.checkpoint(runtime._token)
                await runtime.stop()
                await fake.emit('MESSAGE_CREATE', message(id='TEST_MISSED', mentions=[BOT]))
                resumed = await self.open(fake)
                await self.wait_for(lambda: len(self.rows("SELECT * FROM deliveries WHERE status='committed'")) == 4)
                self.assertEqual([r['final_text'] for r in self.rows('SELECT final_text FROM agent_turns')], ['TEST_REPLY'] * 4)
                auth = [frame for frame in fake.frames if frame['op'] == 6][-1]
                self.assertEqual((auth['d']['session_id'], auth['d']['seq']), (checkpoint.session_id, checkpoint.seq))
                self.assertGreater(resumed.store.checkpoint(resumed._token).seq, checkpoint.seq)
                self.assertEqual({r['target_native_conversation_id'] for r in self.rows('SELECT * FROM deliveries')},
                                 {'TEST_GUILD/TEST_CHANNEL', 'TEST_DM_CHANNEL'})
                self.assertFalse([r for r in fake.requests if r['method'] == 'GET' and r['path'].endswith('/messages')])

    async def test_new_session_reads_back_what_was_said_meanwhile(self):
        def rest(**changes):
            # REST messages name neither their server nor the author's member roles.
            return {key: value for key, value in message(**changes).items() if key != 'guild_id'}
        async def completion(**kwargs):
            return model_response('TEST_REPLY', [], kwargs)
        with patch('src.plugins.ai_chat.agent_loop._create_completion', new=completion):
            async with FakeDiscord() as fake:
                runtime = await self.open(fake)
                await fake.emit('MESSAGE_CREATE', message(id='1000', mentions=[BOT]))
                await fake.emit('MESSAGE_CREATE', message(id='TEST_DM', guild_id=None, channel_id='TEST_DM_CHANNEL',
                                                          author={**USER, 'id': 'TEST_OWNER'}))
                await self.wait_for(lambda: len(self.rows("SELECT * FROM deliveries WHERE status='committed'")) == 2)
                runtime.store.on_session(runtime._token, None)  # Discord no longer resumes this session.
                await runtime.stop()
                fake.responses[('GET', '/channels/TEST_CHANNEL/messages')].append((200, [
                    rest(id='1002', mentions=[BOT]), rest(id='1001'), rest(id='1000', mentions=[BOT])], {}))
                fake.responses[('GET', '/channels/TEST_DM_CHANNEL/messages')].append((403, {'code': 50001}, {}))
                await self.open(fake)
                await self.wait_for(lambda: len(self.rows("SELECT * FROM deliveries WHERE status='committed'")) == 3)
                await self.wait_for(lambda: any(c.args[:2] == ('Discord read-back skipped channel %s: %s', 'TEST_DM_CHANNEL')
                                                for c in self.logger.warning.call_args_list))
        self.assertEqual([r['native_message_id'] for r in self.rows(
            "SELECT native_message_id FROM messages WHERE native_message_id IN ('1000','1001','1002') ORDER BY canonical_message_id")],
            ['1000', '1001', '1002'])
        members = [r for r in fake.requests if r['path'].startswith('/guilds/TEST_GUILD/members/')]
        self.assertEqual([r['path'] for r in members], ['/guilds/TEST_GUILD/members/TEST_USER'])
        sent = self.rows("SELECT native_message_id FROM deliveries WHERE target_native_conversation_id='TEST_GUILD/TEST_CHANNEL'")
        self.assertEqual([r['query']['after'] for r in fake.requests
                          if r['method'] == 'GET' and r['path'] == '/channels/TEST_CHANNEL/messages'], [sent[0]['native_message_id']])

    async def test_read_back_leaves_what_is_past_its_page_limit(self):
        page = [{key: value for key, value in message(id=str(2000 + i)).items() if key != 'guild_id'} for i in range(100)]
        async with FakeDiscord() as fake:
            runtime = await self.open(fake)
            await fake.emit('MESSAGE_CREATE', message(id='1000'))
            await self.wait_for(lambda: bool(self.rows("SELECT * FROM messages WHERE native_message_id='1000'")))
            runtime.store.on_session(runtime._token, None)
            await runtime.stop()
            fake.responses[('GET', '/channels/TEST_CHANNEL/messages')].append((200, page, {}))
            with patch('src.plugins.ai_chat.adapters.discord.runtime.READ_BACK_PAGES', 1):
                await self.open(fake)
                await self.wait_for(lambda: len(self.rows('SELECT * FROM messages WHERE native_message_id LIKE ?', ('2%',))) == 100)
                warning = ('Discord read-back left the rest of channel %s after %d messages', 'TEST_CHANNEL', 100)
                await self.wait_for(lambda: warning in [c.args for c in self.logger.warning.call_args_list])

    async def test_private_wake_after_resume_uses_recorded_owner(self):
        async def completion(**kwargs):
            return model_response('TEST_DM_WAKE_REPLY', [], kwargs)
        with patch('src.plugins.ai_chat.agent_loop._create_completion', new=completion):
            async with FakeDiscord() as fake:
                runtime = await self.open(fake)
                await fake.emit('MESSAGE_CREATE', message(id='TEST_DM_SOURCE', guild_id=None,
                    channel_id='TEST_DM_CHANNEL', author={**USER, 'id': 'TEST_OWNER'}))
                await self.wait_for(lambda: len(self.rows("SELECT * FROM deliveries WHERE status='committed'")) == 1)
                await runtime.stop()
                resumed = await self.open(fake)
                endpoint = EndpointKey(resumed.loaded.account, 'private', 'TEST_DM_CHANNEL')
                self.assertEqual(resumed.store.identity.system_actor(endpoint).native_user_id, 'TEST_OWNER')
                await resumed.services.agent_service.container_wake(endpoint, 'TEST_WAKE', unit='TEST_UNIT')
                await self.wait_for(lambda: len(self.rows("SELECT * FROM deliveries WHERE status='committed'")) == 2)
                posts = [r for r in fake.requests if r['method'] == 'POST']
                self.assertEqual(posts[-1]['path'], '/channels/TEST_DM_CHANNEL/messages')
                self.assertEqual(posts[-1]['payload']['content'], 'TEST_DM_WAKE_REPLY')

    async def test_image_is_cached_before_model_and_long_fenced_answer_is_split(self):
        png = b'\x89PNG\r\n\x1a\nTEST_IMAGE'
        downloads, requests = [], []
        async def fetch(source, *, resolver):
            await resolver.require(source)
            downloads.append(source.node.source)
            return DownloadedContent(png, 'image/png')
        async def completion(**kwargs):
            requests.append(kwargs)
            return model_response('```python\n' + 'TEST_LINE\n' * 500 + '```', [], kwargs)
        with patch('src.plugins.ai_chat.agent_loop._create_completion', new=completion), patch(
                'src.plugins.ai_chat.vision_worker.VisionWorker.prepare_image', return_value=(png, 'image/png')):
            async with FakeDiscord() as fake:
                await self.open(fake, SimpleNamespace(fetch=fetch))
                await fake.emit('MESSAGE_CREATE', message(id='TEST_IMAGE', mentions=[BOT], attachments=[{
                    'id': 'TEST_FILE', 'filename': 'TEST_IMAGE.png', 'size': len(png), 'content_type': 'image/png',
                    'url': 'https://example.invalid/TEST_EXPIRED'}]))
                await self.wait_for(lambda: len(self.rows("SELECT * FROM deliveries WHERE status='committed'")) >= 3)
                self.assertEqual(downloads, ['https://example.invalid/TEST_EXPIRED'])
                self.assertIn(base64.b64encode(png).decode(), str(requests[0]['messages']))
                parts = [r['payload']['content'] for r in fake.requests if r['method'] == 'POST']
                self.assertTrue(all(len(p) <= 2000 and sum(l.startswith('```') for l in p.splitlines()) % 2 == 0 for p in parts))

    async def test_old_message_does_not_rebuild_revoked_member_admission(self):
        async with FakeDiscord() as fake:
            runtime = await self.open(fake)
            await fake.emit('MESSAGE_CREATE', message(id='TEST_STALE_SOURCE'))
            await self.wait_for(lambda: bool(self.rows('SELECT * FROM qq_official_inbound_events WHERE native_message_id=?', ('TEST_STALE_SOURCE',))))
            endpoint = EndpointKey(runtime.loaded.account, 'group', 'TEST_GUILD/TEST_CHANNEL')
            actor = ActorKey(runtime.loaded.account, 'user', '', USER['id'])
            self.assertTrue(runtime.store.identity.admitted(endpoint, actor))
            runtime.store.identity.members.clear()
            inbox_id = self.rows('SELECT inbox_id FROM qq_official_inbound_events WHERE native_message_id=?', ('TEST_STALE_SOURCE',))[0]['inbox_id']
            with patch('src.plugins.ai_chat.agent_loop._create_completion') as completion:
                with self.assertRaisesRegex(ExecutionError, 'turn_source_unavailable'):
                    await runtime._turn(SimpleNamespace(payload={'inbox_id': inbox_id}))
            completion.assert_not_called()
            self.assertFalse(runtime.store.identity.admitted(endpoint, actor))

    async def test_foreground_billing_records_the_physical_discord_source(self):
        from src.plugins.ai_chat.billing_context import active_billing
        from src.plugins.ai_chat.model_billing import ModelBilling
        self.app.model_billing = ModelBilling(self.database)
        async def completion(**kwargs):
            billing = active_billing()
            self.assertIsNotNone(billing)
            receipt = billing.request(self.app.model_catalog.profiles[0])
            await receipt.start()
            await receipt.finish()
            return model_response('TEST_BILLED_REPLY', [], kwargs)
        with patch('src.plugins.ai_chat.agent_loop._create_completion', new=completion):
            async with FakeDiscord() as fake:
                runtime = await self.open(fake)
                await fake.emit('MESSAGE_CREATE', message(id='TEST_BILLED', mentions=[BOT]))
                await self.wait_for(lambda: len(self.rows("SELECT * FROM deliveries WHERE status='committed'")) == 1)
                endpoint = EndpointKey(runtime.loaded.account, 'group', 'TEST_GUILD/TEST_CHANNEL')
                actor = ActorKey(runtime.loaded.account, 'user', '', USER['id'])
                calls = self.rows('SELECT endpoint_key,scope_key,actor_key,purpose FROM model_usage_calls')
                self.assertEqual(calls, [{'endpoint_key': endpoint.key, 'scope_key': endpoint.scope.key,
                                          'actor_key': actor.key, 'purpose': 'turn'}])

    async def test_missing_shared_worker_fails_startup_and_removes_registration(self):
        from src.plugins.ai_chat.adapters.discord.composition import start_account
        self.app.job_worker = None
        self.app.database, self.app.logger = self.database, self.logger
        token_file = self.app.state_dir / 'TEST_TOKEN_FILE'
        token_file.write_text('TEST_BOT_TOKEN')
        token_file.chmod(0o600)
        env = {'AI_DISCORD_ENABLED': 'true', 'AI_DISCORD_APP_ID': 'TEST_APP',
               'AI_DISCORD_ENVIRONMENT': 'test', 'AI_DISCORD_TOKEN_FILE': str(token_file)}
        async with FakeDiscord() as fake:
            def make_runtime(*args, **kwargs):
                return DiscordRuntime(*args, **kwargs,
                    rest_factory=lambda token: RestClient(token, base_url=fake.base_url),
                    gateway_factory=lambda token, **options: GatewayConnection(token, gateway_url=fake.gateway_url, **options))
            with patch('src.plugins.ai_chat.adapters.discord.composition.DiscordRuntime', side_effect=make_runtime):
                with self.assertRaisesRegex(RuntimeError, 'shared durable application worker'):
                    await start_account(self.app, env)
            self.assertEqual(self.app.accounts, {})

    async def test_stopping_account_defers_its_shared_worker_turn(self):
        from src.plugins.ai_chat.conversation_keys import account_job_kind
        started = asyncio.Event()
        async def completion(**kwargs):
            started.set()
            await asyncio.Event().wait()
        with patch('src.plugins.ai_chat.agent_loop._create_completion', new=completion):
            async with FakeDiscord() as fake:
                runtime = await self.open(fake)
                await fake.emit('MESSAGE_CREATE', message(id='TEST_RUNNING', mentions=[BOT]))
                await asyncio.wait_for(started.wait(), 10)
                await runtime.stop()
                kind = account_job_kind('turn', runtime.loaded.account.key)
                await self.wait_for(lambda: any(row['status'] == 'pending' and row['attempts'] == 0
                    for row in self.rows('SELECT status,attempts FROM durable_jobs WHERE kind=?', (kind,))))
                self.assertIn(kind, self.app.job_worker.registered_kinds)
                self.assertFalse(runtime._turn_tasks)

    async def test_real_composition_registers_and_routes_the_account(self):
        from src.plugins.ai_chat.adapters.discord.composition import start_account
        token_file = self.app.state_dir / 'TEST_TOKEN_FILE'
        token_file.write_text('TEST_BOT_TOKEN')
        token_file.chmod(0o600)
        self.app.database, self.app.logger = self.database, self.logger
        env = {'AI_DISCORD_ENABLED': 'true', 'AI_DISCORD_APP_ID': 'TEST_APP',
               'AI_DISCORD_ENVIRONMENT': 'test', 'AI_DISCORD_TOKEN_FILE': str(token_file),
               'AI_DISCORD_OWNER_USER_IDS': 'TEST_OWNER'}
        seen = asyncio.Event()
        async def shared_job(job):
            seen.set()
            return {}
        self.app.job_worker.register('TEST_SHARED_JOB', shared_job)
        self.app.job_store.enqueue(kind='TEST_SHARED_JOB', idempotency_key='TEST_SHARED', scope_key='TEST_SCOPE', payload={})
        await asyncio.wait_for(seen.wait(), 10)
        async with FakeDiscord() as fake:
            def make_runtime(*args, **kwargs):
                runtime = DiscordRuntime(*args, **kwargs,
                    rest_factory=lambda token: RestClient(token, base_url=fake.base_url),
                    gateway_factory=lambda token, **options: GatewayConnection(token, gateway_url=fake.gateway_url, **options))
                self.addAsyncCleanup(runtime.stop)
                return runtime
            async def completion(**kwargs):
                return model_response('TEST_COMPOSED_REPLY', [], kwargs)
            with patch('src.plugins.ai_chat.adapters.discord.composition.DiscordRuntime', side_effect=make_runtime), patch(
                    'src.plugins.ai_chat.agent_loop._create_completion', new=completion):
                self.assertTrue(await start_account(self.app, env))
                account = AccountKey('discord', 'TEST_APP', 'test')
                entry = self.app.accounts[account.key]
                self.assertIs(entry.delivery, entry.adapter.outbox)
                self.assertIs(entry.services, entry.adapter.services)
                self.assertFalse(hasattr(entry.adapter, 'turn_worker'))
                self.assertEqual(len(self.app.job_worker.registered_kinds), 2)
                self.assertIn('TEST_SHARED_JOB', self.app.job_worker.registered_kinds)
                await fake.emit('MESSAGE_CREATE', message(id='TEST_COMPOSED', mentions=[BOT]))
                await self.wait_for(lambda: len(self.rows("SELECT * FROM deliveries WHERE status='committed'")) == 1)
                self.assertEqual(self.rows('SELECT final_text FROM agent_turns')[0]['final_text'], 'TEST_COMPOSED_REPLY')

    async def test_runtime_wires_shared_background_and_file_delivery(self):
        async def completion(**kwargs):
            return model_response('TEST_REPLY', [], kwargs)
        with patch('src.plugins.ai_chat.agent_loop._create_completion', new=completion):
            async with FakeDiscord() as fake:
                runtime = await self.open(fake)
                self.assertIsNotNone(runtime.services.agent_service)
                self.assertIsNotNone(runtime.services.file_service)
                self.assertIs(runtime.sender.uploader, runtime.services.file_service.uploader)
                await fake.emit('MESSAGE_CREATE', message(id='TEST_FILE_SOURCE', mentions=[BOT]))
                await self.wait_for(lambda: len(self.rows("SELECT * FROM deliveries WHERE status='committed'")) == 1)
                endpoint = EndpointKey(runtime.loaded.account, 'group', 'TEST_GUILD/TEST_CHANNEL')
                actor = ActorKey(runtime.loaded.account, 'user', '', USER['id'])
                result = await runtime.services.file_service.send_bytes(endpoint=endpoint, requester=actor,
                    content=b'TEST_ATTACHMENT', filename='TEST_FILE.txt', logical_key='TEST_FILE_DELIVERY',
                    source_scope_key=endpoint.scope.key, expires_at=int(runtime.store.clock()) + 300)
                self.assertEqual(result.status, 'committed')
                sent = [request for request in fake.requests if request['method'] == 'POST' and request.get('files')]
                self.assertEqual(sent[0]['files']['files[0]'][2], b'TEST_ATTACHMENT')
                await runtime.stop()
                self.assertIsNone(runtime.services.agent_service)
                self.assertIsNone(runtime.services.file_service)

    async def test_disabled_and_invalid_credentials_fail_without_gateway(self):
        disabled = DiscordRuntime(DiscordConfig(), Mock(), application=self.app, logger=self.logger, rest_factory=Mock())
        self.assertFalse(await disabled.start())
        disabled.rest_factory.assert_not_called()
        await disabled.stop()
        async with FakeDiscord() as fake:
            fake.responses[('GET', '/users/@me')].append((401, {'code': 0, 'message': 'TEST_BAD_TOKEN'}, {}))
            runtime = DiscordRuntime(self.config, self.database, application=self.app, logger=self.logger,
                rest_factory=lambda token: RestClient(fake.token, base_url=fake.base_url))
            with self.assertRaisesRegex(RuntimeError, 'Discord token verification failed'):
                await runtime.start()
            self.assertEqual(fake.frames, [])
