"""Two real account compositions share the job worker and VM callback router."""
import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from src.plugins.ai_chat.background_tools import workspace_owner
from src.plugins.ai_chat.sandbox_identity import run
from tests import test_two_platforms_runtime as both
from tests.fake_discord import FakeDiscord
from tests.fake_platform import FakePlatform
from tests.postgres_fixture import isolated_postgres_for_test


class FakeGuests:
    """Only the guest process/files are fake; lifecycle and token storage are real."""
    def __init__(self, root, owners):
        self.root, self.owners = root, owners
        self.boot = root / 'TEST_BOOT'
        self.boot.write_text('00000000-0000-4000-8000-000000000001')
        self.locks = {sid: asyncio.Lock() for sid in owners}

    @asynccontextmanager
    async def io_lock(self, sid):
        async with self.locks[sid]:
            yield

    async def _metadata(self, owner, sid):
        if self.owners[sid] != owner:
            raise PermissionError('TEST_VM_OWNER_MISMATCH')
        return {}

    async def _running(self, sid):
        return sid in self.owners

    async def _guest_exec(self, sid, executable, args, *, input_bytes, timeout):
        result = run(json.loads(input_bytes), directory=self.root / sid, boot_file=self.boot)
        return 0, json.dumps(result).encode(), b''


class SharedJobAndVMTests(unittest.IsolatedAsyncioTestCase):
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

    async def wait(self, predicate):
        async with asyncio.timeout(20):
            while not predicate():
                await asyncio.sleep(.03)

    async def seed(self, qq, discord):
        await asyncio.gather(
            qq.emit('C2C_MESSAGE_CREATE', {'id': 'TEST_SOURCE', 'content': 'TEST_QQ',
                'author': {'user_openid': both.NATIVE}, 'timestamp': both.datetime.now(both.timezone.utc).isoformat()}),
            discord.emit('MESSAGE_CREATE', both.message(id='TEST_SOURCE', guild_id=None, channel_id=both.NATIVE,
                author={**both.USER, 'id': both.NATIVE}, content='TEST_DISCORD')))
        await self.wait(lambda: len(self.rows("SELECT * FROM deliveries WHERE status='committed'")) == 2)

    def assert_replies(self, qq, discord, jobs=None):
        qq_texts = [row['payload']['markdown']['content'] for row in qq.received]
        posts = [row for row in discord.requests if row['method'] == 'POST']
        discord_texts = [row['payload']['content'] for row in posts]
        self.assertEqual(len(qq_texts), 2)
        self.assertEqual([row['path'] for row in posts], [f'/channels/{both.NATIVE}/messages'] * 2)
        self.assertEqual((qq_texts[0], discord_texts[0]), ('TEST_REPLY_qq-official', 'TEST_REPLY_discord'))
        if jobs is None:
            self.assertEqual((qq_texts[1], discord_texts[1]), ('TEST_REPLY_qq-official', 'TEST_REPLY_discord'))
        else:
            self.assertIn(f"job#{jobs['qq-official']}", qq_texts[1])
            self.assertIn(f"job#{jobs['discord']}", discord_texts[1])

    async def test_two_real_background_workers_route_to_own_account(self):
        entered, release = set(), asyncio.Event()
        async with FakePlatform() as qq, FakeDiscord() as discord:
            async with both.application(both.configuration(self.root, self.database, qq, discord), both.reply) as host:
                await self.seed(qq, discord)
                router = host.context.gateway_router
                jobs = {}
                for platform, endpoint in both.ENDPOINTS.items():
                    agent = host.context.accounts[endpoint.account.key].services.agent_service
                    async def engine(row, session, *, feedback, progress, trace, expected=endpoint):
                        self.assertEqual(session.inbound.endpoint, expected)
                        billing = router.billing(SimpleNamespace(source=row, current=AsyncMock()))
                        self.assertEqual(billing.source.endpoint, expected)
                        entered.add(expected.account.platform)
                        await asyncio.wait_for(release.wait(), 15)
                        return '结果：成功\nTEST_JOB_' + expected.account.platform
                    agent.runner.engine = engine
                    agent.runner.save_report = AsyncMock()
                    event, = self.rows('SELECT * FROM qq_official_inbound_events WHERE account_key=? AND native_message_id=?',
                                       (endpoint.account.key, 'TEST_SOURCE'))
                    route, = self.rows('SELECT * FROM qq_official_endpoints WHERE endpoint_key=?', (endpoint.key,))
                    message_row, = self.rows('SELECT sender_actor_key FROM messages WHERE canonical_message_id=?',
                                             (event['canonical_message_id'],))
                    self.assertEqual(message_row['sender_actor_key'], both.ACTORS[platform].key)
                    source = dict(account_key=endpoint.account.key, endpoint_key=endpoint.key,
                        actor_key=message_row['sender_actor_key'], scope_key=endpoint.scope.key, source_execution_id=None,
                        canonical_message_id=event['canonical_message_id'], native_message_id='TEST_SOURCE',
                        endpoint_generation=route['generation'], route_epoch=route['route_epoch'])
                    with agent.store.transaction() as cursor:
                        jobs[platform] = agent.store.submit(cursor, kind=agent.kind, key='TEST_JOB_' + platform,
                            source=source, task='TEST_TASK', title='TEST_TITLE', profile='test')['job_id']
                try:
                    await self.wait(lambda: entered == set(both.ACCOUNTS))
                finally:
                    release.set()
                await self.wait(lambda: len(self.rows("SELECT * FROM background_jobs WHERE state='completed'")) == 2)
                for platform, job_id in jobs.items():
                    row, = self.rows('SELECT * FROM background_jobs WHERE job_id=?', (job_id,))
                    self.assertEqual((row['account_key'], row['endpoint_key'], row['report']),
                                     (both.ACCOUNTS[platform].key, both.ENDPOINTS[platform].key,
                                      '结果：成功\nTEST_JOB_' + platform))
                await self.wait(lambda: len(self.rows("SELECT * FROM deliveries WHERE status='committed'")) == 4)
                self.assert_replies(qq, discord, jobs)

    async def test_two_vm_callbacks_and_tokens_route_to_own_lifecycle(self):
        async with FakePlatform() as qq, FakeDiscord() as discord:
            async with both.application(both.configuration(self.root, self.database, qq, discord), both.reply) as host:
                await self.seed(qq, discord)
                router = host.context.gateway_router
                owners = {'s123450': workspace_owner(both.ENDPOINTS['qq-official']),
                          's123451': workspace_owner(both.ENDPOINTS['discord'])}
                guests = FakeGuests(self.root, owners)
                scopes = {}
                for (platform, endpoint), sid in zip(both.ENDPOINTS.items(), owners):
                    lifecycle = router.accounts[endpoint.account.key].lifecycle
                    self.assertIs(lifecycle, host.context.accounts[endpoint.account.key].services.agent_service.vm_lifecycle)
                    lifecycle.manager = lifecycle.credentials.manager = guests
                    await router.starting(owners[sid], sid)
                    source = await router.ready(owners[sid], sid)
                    self.assertEqual(source.endpoint, endpoint)
                    token = (self.root / sid / 'token').read_text()
                    scopes[platform] = await router.authorize(token, write=True)
                    self.assertEqual(scopes[platform].identity.endpoint, endpoint)
                responses = await asyncio.gather(*(router.tool_session(scope).execute_tool(
                    'units_wake', {'text': 'TEST_WAKE_' + platform, 'unit': 'TEST_UNIT'})
                    for platform, scope in scopes.items()))
                self.assertTrue(all(json.loads(value)['accepted'] for value in responses))
                await self.wait(lambda: len(self.rows("SELECT * FROM deliveries WHERE status='committed'")) == 4)
                self.assert_replies(qq, discord)
                for sid, owner in owners.items():
                    self.assertTrue(await router.stopping(owner, sid))
                for scope in scopes.values():
                    with self.assertRaises(PermissionError):
                        await scope.current()
