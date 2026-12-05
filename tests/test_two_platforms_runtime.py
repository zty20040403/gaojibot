"""Two real account compositions, loopback transports and a SIGKILL restart."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi import FastAPI

from src.discord_api.gateway import GatewayConnection
from src.discord_api.http import RestClient
from src.plugins.ai_chat.adapters.discord.runtime import DiscordRuntime
from src.plugins.ai_chat.adapters.qq_official.runtime import OfficialRuntime, open_official_protocol
from src.plugins.ai_chat.application_runtime import OfficialApplicationRuntime
from src.plugins.ai_chat.billing_context import active_billing
from src.plugins.ai_chat.config import Settings
from src.plugins.ai_chat.platform_types import AccountKey, ActorKey, EndpointKey
from src.plugins.ai_chat.runtime import AppContext
from tests.fake_discord import FakeDiscord, USER, message
from tests.fake_platform import FakePlatform
from tests.postgres_fixture import isolated_postgres_for_test, validate_test_database
from tests.test_job_gateway import free_port
from tests.test_qq_official_turn_endtoend import model_response


NATIVE = 'TEST_SAME_NATIVE'
APP_ID = 'TEST_APP_ID'
ACCOUNTS = {p: AccountKey(p, APP_ID, 'test') for p in ('qq-official', 'discord')}
ENDPOINTS = {p: EndpointKey(a, 'private', NATIVE) for p, a in ACCOUNTS.items()}
ACTORS = {p: ActorKey(a, 'c2c_user' if p == 'qq-official' else 'user', '', NATIVE)
          for p, a in ACCOUNTS.items()}


def private(path, text):
    path.touch(mode=0o600)
    path.write_text(text)
    return str(path)


def configuration(root, database, qq, discord):
    env = {'AI_QQ_OFFICIAL_ENABLED': 'true', 'AI_QQ_OFFICIAL_OWNER_OPENIDS': NATIVE,
           'AI_QQ_OFFICIAL_API_BASE': qq.base_url,
           'AI_QQ_OFFICIAL_APP_ID_FILE': private(root / 'app-id', APP_ID),
           'AI_QQ_OFFICIAL_APP_SECRET_FILE': private(root / 'app-secret', qq.app_secret),
           'AI_QQ_OFFICIAL_BIND_PEPPER_FILE': private(root / 'pepper', 'a' * 64),
           'AI_QQ_OFFICIAL_HOST_CONFIG_FILE': private(root / 'host.json', json.dumps(
               {'version': 1, 'account': ACCOUNTS['qq-official'].key})),
           'AI_DISCORD_ENABLED': 'true', 'AI_DISCORD_APP_ID': APP_ID,
           'AI_DISCORD_ENVIRONMENT': 'test', 'AI_DISCORD_OWNER_USER_IDS': NATIVE,
           'AI_DISCORD_TOKEN_FILE': private(root / 'discord-token', discord.token)}
    return dict(root=str(root), dsn=database.dsn, schema=database.schema, env=env,
                discord_rest=discord.base_url, discord_gateway=discord.gateway_url,
                port=free_port())


@asynccontextmanager
async def application(config, completion):
    validate_test_database(config['dsn'])
    root = Path(config['root'])
    chosen = replace(Settings.from_env({}), postgres_dsn=config['dsn'], postgres_schema=config['schema'],
        admin_enabled=False, sandbox_enabled=False, ledger_enabled=True, turn_journal_enabled=True,
        outbox_enabled=True, quota_enabled=True, durable_jobs_enabled=True, search_enabled=False,
        semantic_enabled=False, media_enabled=False, observability_enabled=False, archive_enabled=False,
        model_default_profile='test', model_simple_chat_profile='', local_model_profile='',
        model_profiles_json=json.dumps({'default': 'test', 'profiles': {'test': {
            'provider': 'openai', 'model': 'TEST_MODEL', 'api_key_required': False}}}),
        background_gateway_port=config['port'], durable_job_concurrency=8,
        durable_job_poll_seconds=.1, durable_job_lease_seconds=10)

    @asynccontextmanager
    async def protocol(*args, **kwargs):
        async with open_official_protocol(*args, **kwargs) as gateway:
            run = gateway.run
            async def authenticated_ready(callback):
                async def forward(frame):
                    if frame.get('t') == 'READY':
                        frame = {**frame, 'd': {**frame['d'], 'user': {'id': 'TEST_BOT', 'bot': True}}}
                    await callback(frame)
                await run(forward)
            gateway.run = authenticated_ready
            yield gateway

    def qq_runtime(*args, **kwargs):
        return OfficialRuntime(*args, **kwargs, allow_test_server=True, protocol_factory=protocol,
                               probe_seconds=.05, retry_seconds=.05)

    def discord_runtime(*args, **kwargs):
        return DiscordRuntime(*args, **kwargs,
            rest_factory=lambda token: RestClient(token, base_url=config['discord_rest']),
            gateway_factory=lambda token, **options: GatewayConnection(
                token, gateway_url=config['discord_gateway'], **options))

    host = OfficialApplicationRuntime(chosen, state_dir=root / 'state', cache_dir=root / 'cache',
        project_root=root, env=config['env'], logger=logging.getLogger(__name__))

    async def billed_completion(**kwargs):
        billing = active_billing()
        receipt = billing.request(host.context.model_catalog.resolve('test'))
        await receipt.start()
        try:
            return await completion(billing.source.endpoint, kwargs)
        finally:
            await receipt.finish()

    with patch('src.plugins.ai_chat.adapters.qq_official.composition.OfficialRuntime', new=qq_runtime), patch(
            'src.plugins.ai_chat.adapters.discord.composition.DiscordRuntime', new=discord_runtime), patch(
            'src.plugins.ai_chat.agent_loop._create_completion', new=billed_completion):
        try:
            await host.start(FastAPI())
            async with asyncio.timeout(20):
                while any(e.services.agent_service is None for e in host.context.accounts.values()):
                    await asyncio.sleep(.02)
            yield host
        finally:
            await host.close()


async def reply(endpoint, kwargs):
    return model_response('TEST_REPLY_' + endpoint.account.platform, [], kwargs)


@asynccontextmanager
async def overlapping_sends(entered, release):
    class QQ(FakePlatform):
        async def _send(self, request):
            entered.add('qq-official')
            await release.wait()
            return await super()._send(request)

    class Discord(FakeDiscord):
        async def _rest(self, request):
            if request.method == 'POST' and request.path.endswith('/messages'):
                entered.add('discord')
                await release.wait()
            return await super()._rest(request)

    async with QQ() as qq, Discord() as discord:
        try:
            yield qq, discord
        finally:
            release.set()


async def crash_child(path):
    config = json.loads(Path(path).read_text())
    root = Path(config['root'])
    async def blocked(endpoint, kwargs):
        (root / ('entered-' + endpoint.account.platform)).touch()
        await asyncio.Event().wait()
    async with application(config, blocked):
        (root / 'child-ready').touch()
        await asyncio.Event().wait()


class BothPlatformsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.database = isolated_postgres_for_test(self)
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def rows(self, sql, args=()):
        connection = self.database.store_connection()
        try:
            return [dict(row) for row in connection.execute(sql, args).fetchall()]
        finally:
            connection.close()

    async def wait(self, predicate, timeout=20):
        async with asyncio.timeout(timeout):
            while not predicate():
                await asyncio.sleep(.03)

    async def emit(self, qq, discord, native, platform=None):
        calls = []
        if platform in (None, 'qq-official'):
            calls.append(qq.emit('C2C_MESSAGE_CREATE', {'id': native, 'content': 'TEST_ONLY_QQ_' + native,
                'author': {'user_openid': NATIVE}, 'timestamp': datetime.now(timezone.utc).isoformat()}))
        if platform in (None, 'discord'):
            calls.append(discord.emit('MESSAGE_CREATE', message(id=native, guild_id=None,
                channel_id=NATIVE, author={**USER, 'id': NATIVE}, content='TEST_ONLY_DISCORD_' + native)))
        await asyncio.gather(*calls)

    async def delivered(self, count, timeout=20):
        await self.wait(lambda: len(self.rows("SELECT * FROM deliveries WHERE status='committed'")) == count, timeout)

    def assert_wiring(self, host):
        context = host.context
        self.assertIsInstance(context, AppContext)
        self.assertEqual(set(context.accounts), {a.key for a in ACCOUNTS.values()})
        self.assertEqual(set(context.gateway_router.accounts), set(context.accounts))
        self.assertIs(context.sandbox_manager.conversation_lifecycle, context.gateway_router)
        self.assertIs(context.job_gateway.vm_authority, context.gateway_router)
        self.assertFalse(context.job_gateway.http_task.done())
        for entry in context.accounts.values():
            self.assertIs(entry.adapter.application, context)
            self.assertIs(entry.delivery, entry.adapter.outbox)
            self.assertIs(entry.adapter.journal, context.turn_journal)
            self.assertIs(entry.services.agent_service.gateway, context.job_gateway)

    async def test_parallel_same_native_ids_and_physical_billing(self):
        entered, release = set(), asyncio.Event()
        async def completion(endpoint, kwargs):
            platform = endpoint.account.platform
            entered.add(platform)
            self.assertNotIn('TEST_ONLY_DISCORD_' if platform == 'qq-official' else 'TEST_ONLY_QQ_',
                             json.dumps(kwargs['messages']))
            await release.wait()
            return await reply(endpoint, kwargs)
        sending, send_release = set(), asyncio.Event()
        async with overlapping_sends(sending, send_release) as (qq, discord):
            config = configuration(self.root, self.database, qq, discord)
            async with application(config, completion) as host:
                self.assert_wiring(host)
                await self.emit(qq, discord, NATIVE)
                await self.wait(lambda: len(entered) == 2)
                self.assertEqual(self.rows('SELECT status FROM agent_turns'), [{'status': 'running'}] * 2)
                release.set()
                await self.wait(lambda: len(sending) == 2)
                self.assertEqual(qq.received, [])
                self.assertEqual([r for r in discord.requests if r['method'] == 'POST'], [])
                send_release.set()
                await self.delivered(2)
                await self.emit(qq, discord, 'TEST_SECOND')
                await self.delivered(4)
                for platform, endpoint in ENDPOINTS.items():
                    inbox = self.rows('SELECT canonical_message_id FROM qq_official_inbound_events '
                        'WHERE account_key=? AND native_message_id=?', (endpoint.account.key, NATIVE))
                    self.assertEqual(len(inbox), 1)
                    calls = self.rows('SELECT endpoint_key,scope_key,actor_key,purpose FROM model_usage_calls '
                                      'WHERE endpoint_key=?', (endpoint.key,))
                    self.assertEqual(calls, [dict(endpoint_key=endpoint.key, scope_key=endpoint.scope.key,
                                                actor_key=ACTORS[platform].key, purpose='turn')] * 2)
                    self.assertEqual(len(self.rows('SELECT * FROM messages WHERE source_endpoint_key=? '
                                                  "AND direction='inbound'", (endpoint.key,))), 2)
                self.assertEqual(len({r['canonical_message_id'] for r in self.rows(
                    'SELECT canonical_message_id FROM qq_official_inbound_events WHERE native_message_id=?', (NATIVE,))}), 2)
                self.assertEqual([r['payload']['markdown']['content'] for r in qq.received],
                                 ['TEST_REPLY_qq-official'] * 2)
                posts = [r for r in discord.requests if r['method'] == 'POST']
                self.assertEqual([(r['path'], r['payload']['content']) for r in posts],
                                 [(f'/channels/{NATIVE}/messages', 'TEST_REPLY_discord')] * 2)
                self.assertEqual({r['status'] for r in self.rows('SELECT status FROM agent_turns')}, {'succeeded'})

    async def stop_one(self, stopped):
        entered, release = set(), asyncio.Event()
        async def completion(endpoint, kwargs):
            entered.add(endpoint.account.platform)
            await release.wait()
            return await reply(endpoint, kwargs)
        survivor = 'discord' if stopped == 'qq-official' else 'qq-official'
        async with FakePlatform() as qq, FakeDiscord() as discord:
            async with application(configuration(self.root, self.database, qq, discord), completion) as host:
                self.assert_wiring(host)
                await self.emit(qq, discord, 'TEST_STOP_RUNNING')
                await self.wait(lambda: len(entered) == 2)
                entry = host.context.accounts[ACCOUNTS[survivor].key]
                token, agent = entry.adapter._token, entry.services.agent_service
                await host.context.accounts[ACCOUNTS[stopped].key].adapter.stop()
                self.assertIs(entry.services.agent_service, agent)
                self.assertIs(entry.adapter._token, token)
                self.assertIn(ACCOUNTS[survivor].key, host.context.gateway_router.accounts)
                self.assertNotIn(ACCOUNTS[stopped].key, host.context.gateway_router.accounts)
                self.assertFalse(host.context.job_gateway.http_task.done())
                release.set()
                await self.delivered(1)
                await self.emit(qq, discord, 'TEST_AFTER_STOP', survivor)
                await self.delivered(2)
                self.assertEqual({r['account_key'] for r in self.rows('SELECT account_key FROM deliveries')},
                                 {ACCOUNTS[survivor].key})
                self.assertEqual(len(qq.received), 2 if survivor == 'qq-official' else 0)
                self.assertEqual(len([r for r in discord.requests if r['method'] == 'POST']),
                                 2 if survivor == 'discord' else 0)

    async def test_stop_qq_keeps_discord_running(self):
        await self.stop_one('qq-official')

    async def test_stop_discord_keeps_qq_running(self):
        await self.stop_one('discord')

    async def test_sigkill_recovers_both_journals_and_gateway_resume(self):
        async with FakePlatform() as qq, FakeDiscord() as discord:
            config = configuration(self.root, self.database, qq, discord)
            path = private(self.root / 'child.json', json.dumps(config))
            with (self.root / 'child.log').open('w') as log:
                process = await asyncio.create_subprocess_exec(sys.executable, '-m',
                    'tests.test_two_platforms_runtime', '--crash-child', path,
                    env={k: v for k, v in os.environ.items() if k not in {'AI_POSTGRES_DSN', 'AI_POSTGRES_SCHEMA'}},
                    cwd=Path(__file__).resolve().parents[1], stdout=log, stderr=subprocess.STDOUT)
                try:
                    await self.wait(lambda: (self.root / 'child-ready').exists())
                    await self.emit(qq, discord, 'TEST_CRASH_RUNNING')
                    await self.wait(lambda: all((self.root / ('entered-' + p)).exists() for p in ACCOUNTS))
                    before = self.rows('SELECT execution_id,journal_turn_id,account_key,checkpoint_json '
                                       'FROM qq_official_turn_executions ORDER BY account_key')
                    self.assertEqual(len(before), 2)
                    self.assertTrue(all(json.loads(r['checkpoint_json'])['loop']['resumable'] for r in before))
                    journal = self.rows('SELECT turn_id,checkpoint_json FROM agent_turns ORDER BY turn_id')
                    self.assertEqual({r['turn_id']: r['checkpoint_json'] for r in journal},
                                     {r['journal_turn_id']: r['checkpoint_json'] for r in before})
                    self.assertEqual(self.rows('SELECT status FROM agent_turns'), [{'status': 'running'}] * 2)
                    checkpoints = self.rows('SELECT account_key,session_id,durable_seq,fencing_epoch '
                                            'FROM qq_official_accounts ORDER BY account_key')
                    process.kill()  # SIGKILL: no runtime.stop(), finally blocks or journal cleanup.
                    self.assertEqual(await asyncio.wait_for(process.wait(), 10), -signal.SIGKILL)
                finally:
                    if process.returncode is None:
                        process.kill()
                        await process.wait()
                self.assertEqual(self.rows('SELECT status FROM agent_turns'), [{'status': 'running'}] * 2)
                await self.wait(lambda: not qq.connections and not discord.connections)
                await self.emit(qq, discord, 'TEST_MISSED_WHILE_DEAD')
                async with application(config, reply) as host:
                    self.assert_wiring(host)
                    await self.delivered(4, timeout=45)
                    after = self.rows('SELECT execution_id,journal_turn_id,account_key FROM qq_official_turn_executions '
                                      "WHERE source_native_message_id='TEST_CRASH_RUNNING' ORDER BY account_key")
                    self.assertEqual(after, [{k: v for k, v in r.items() if k != 'checkpoint_json'} for r in before])
                    self.assertEqual(len(self.rows('SELECT * FROM agent_turns')), 4)
                    self.assertEqual({r['status'] for r in self.rows('SELECT status FROM agent_turns')}, {'succeeded'})
                    self.assertTrue(all(r['checkpoint_json'] is None for r in self.rows(
                        'SELECT checkpoint_json FROM qq_official_turn_executions')))
                    self.assertEqual(qq.resume_count, 1)
                    self.assertEqual(qq.identify_count, 1)
                    auth = [f for f in discord.frames if f['op'] == 6]
                    discord_checkpoint = next(r for r in checkpoints if r['account_key'] == ACCOUNTS['discord'].key)
                    self.assertEqual([(f['d']['session_id'], f['d']['seq']) for f in auth],
                                     [(discord_checkpoint['session_id'], discord_checkpoint['durable_seq'])])
                    for previous in checkpoints:
                        current = next(r for r in self.rows('SELECT * FROM qq_official_accounts')
                                       if r['account_key'] == previous['account_key'])
                        self.assertGreater(current['fencing_epoch'], previous['fencing_epoch'])
                        self.assertGreater(current['durable_seq'], previous['durable_seq'])
                    self.assertEqual(len(qq.received), 2)
                    self.assertEqual(len([r for r in discord.requests if r['method'] == 'POST']), 2)


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--crash-child':
        asyncio.run(crash_child(sys.argv[2]))
    else:
        unittest.main()
